from collections import deque
import copy
import ctypes
import datetime
import gc
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib
import importlib.util
import json
import math
import os
import platform
import random
import re
import shutil
import struct
import subprocess
import sys
import tarfile
import threading
import time
import urllib.parse
import urllib.request
import wave
import zipfile
from pathlib import Path

from niki_deps import (
    DEPENDENCY_SPECS,
    _format_size_mb,
    activate_vlc_env,
    count_missing_essentials,
    get_all_dependency_statuses,
    install_all_dependencies,
    install_dependency,
    install_vlc as _deps_install_vlc,
    is_valid_vlc_dir as _deps_is_valid_vlc_dir,
    locate_binary as _deps_locate_binary,
    locate_vlc_dir as _deps_locate_vlc_dir,
    sync_memory_on_startup,
)
from niki_paths import (
    BIN_DIR as _NIKI_BIN_DIR,
    CHIME_WAV_FILE as _NIKI_CHIME_WAV_FILE,
    CONFIG_DIR as _NIKI_CONFIG_DIR,
    CONFIG_FILE as _NIKI_CONFIG_FILE,
    DOWNLOADS_INDEX_FILE as _NIKI_DOWNLOADS_INDEX_FILE,
    QT_MEDIA_GUARD_FILE as _QT_MEDIA_GUARD_FILE,
    VLC_PORTABLE_DIR as _VLC_PORTABLE_DIR,
    YTDLP_CACHE_DIR as _NIKI_YTDLP_CACHE_DIR,
    add_windows_dll_directory,
    configure_runtime_env,
    get_logger,
    get_ssl_context,
    is_frozen,
    prepend_env_path,
    resource_path,
    set_windows_app_user_model_id,
    win_silent_subprocess_kwargs,
)

_NIKI_LOGGER = configure_runtime_env()
_MEDIA_HUB_DIR = _NIKI_CONFIG_DIR
_ACTIVE_PLAYER_ENGINE = "vlc"


def _detect_low_end_pc() -> bool:
    try:
        cpus = int(os.cpu_count() or 2)
    except Exception:
        cpus = 2
    total_gb = 8.0
    try:
        if os.name == "nt":
            class _MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("sullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]
            stat = _MEMORYSTATUSEX()
            stat.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
                total_gb = float(stat.ullTotalPhys) / float(1024 ** 3)
        elif Path("/proc/meminfo").is_file():
            for line in Path("/proc/meminfo").read_text(encoding="utf-8", errors="ignore").splitlines():
                if line.startswith("MemTotal:"):
                    kb = int(line.split()[1])
                    total_gb = float(kb) / float(1024 ** 2)
                    break
    except Exception:
        pass
    return cpus <= 2 or total_gb <= 4.5


LOW_END_PC = _detect_low_end_pc()


def _read_media_backend_pref() -> str:
    cfg = _NIKI_CONFIG_FILE
    if cfg.is_file():
        try:
            data = json.loads(cfg.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                val = str(data.get("media_backend") or "auto").strip().lower()
                if val in ("auto", "vlc", "pyav", "ffmpeg", "windows"):
                    return val
        except Exception:
            pass
    return "auto"


def _has_windows_media_plugin() -> bool:
    try:
        spec = importlib.util.find_spec("PyQt6.QtCore") or importlib.util.find_spec("PyQt6")
        if not spec or not spec.origin:
            return False
        p = Path(spec.origin).parent
        roots = {p, p.parent}
        for base in roots:
            for qt_dir in ("Qt6", "Qt"):
                if (base / qt_dir / "plugins" / "multimedia" / "windowsmediaplugin.dll").is_file():
                    return True
        return False
    except Exception:
        return False


def _read_qt_media_guard() -> dict:
    if _QT_MEDIA_GUARD_FILE.is_file():
        try:
            raw = json.loads(_QT_MEDIA_GUARD_FILE.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return raw
        except Exception:
            pass
    return {}


def _set_qt_media_guard(pending: bool, reset_failures: bool = False, force_pyav: bool | None = None):
    try:
        _MEDIA_HUB_DIR.mkdir(parents=True, exist_ok=True)
        prev = _read_qt_media_guard()
        failures = 0 if reset_failures else int(prev.get("ffmpeg_crash_count") or 0)
        persisted_pyav = False if reset_failures else bool(prev.get("force_pyav"))
        if force_pyav is not None:
            persisted_pyav = bool(force_pyav)
        payload = {
            "pending_ffmpeg_probe": bool(pending),
            "ffmpeg_crash_count": failures,
            "force_pyav": persisted_pyav,
        }
        _QT_MEDIA_GUARD_FILE.write_text(json.dumps(payload), encoding="utf-8")
    except Exception:
        pass


_backend_pref = _read_media_backend_pref()
_guard_state = _read_qt_media_guard()
_had_ffmpeg_crash = bool(_guard_state.get("pending_ffmpeg_probe"))

if os.name == "nt":
    os.environ["QT_FFMPEG_DECODING_HW_DEVICE_TYPES"] = ","
    os.environ["QT_FFMPEG_ENCODING_HW_DEVICE_TYPES"] = ","
    os.environ.setdefault("QT_DISABLE_HW_TEXTURES_CONVERSION", "1")
    _win_plugin_ok = _has_windows_media_plugin()
else:
    _win_plugin_ok = False

if _backend_pref in ("auto", "vlc"):
    _ACTIVE_PLAYER_ENGINE = "vlc"
elif _backend_pref == "pyav":
    _ACTIVE_PLAYER_ENGINE = "pyav"
elif _backend_pref == "windows" and _win_plugin_ok:
    os.environ["QT_MEDIA_BACKEND"] = "windows"
    _ACTIVE_PLAYER_ENGINE = "qt_windows"
elif _backend_pref == "ffmpeg":
    os.environ["QT_MEDIA_BACKEND"] = "ffmpeg"
    _ACTIVE_PLAYER_ENGINE = "qt_ffmpeg"
else:
    _ACTIVE_PLAYER_ENGINE = "vlc"

print(
    f"[Niki] Motor multimedia: {_ACTIVE_PLAYER_ENGINE} | pref={_backend_pref} "
    f"| win_plugin={_win_plugin_ok} | crash_previo={_had_ffmpeg_crash}"
)


def _bootstrap_pyqt6():
    try:
        import PyQt6.QtWidgets  # noqa: F401
        return
    except ImportError:
        if is_frozen():
            _NIKI_LOGGER.error("PyQt6 missing in frozen executable.")
            sys.exit(1)
        print("PyQt6 no está instalado. Instalando PyQt6...")
        subprocess.check_call([sys.executable, "-m", "pip", "install", "--upgrade", "PyQt6"])
        importlib.invalidate_caches()
        subprocess.Popen([sys.executable, os.path.abspath(__file__), *sys.argv[1:]])
        sys.exit(0)


_bootstrap_pyqt6()

from PyQt6.QtCore import (
    QByteArray,
    QEasingCurve,
    QEvent,
    QObject,
    QPoint,
    QPropertyAnimation,
    QRect,
    QRectF,
    Qt,
    QThread,
    QTimer,
    QUrl,
    pyqtSignal,
)
from PyQt6.QtGui import (
    QBitmap,
    QColor,
    QCursor,
    QDesktopServices,
    QFont,
    QFontMetrics,
    QGuiApplication,
    QIcon,
    QImage,
    QKeySequence,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPalette,
    QPen,
    QPixmap,
    QRadialGradient,
    QRegion,
    QShortcut,
)
from PyQt6.QtSvg import QSvgRenderer
from PyQt6.QtWidgets import (
    QApplication,
    QBoxLayout,
    QButtonGroup,
    QCheckBox,
    QColorDialog,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSlider,
    QStackedWidget,
    QTextEdit,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

# Reproductor nativo PyQt6 / PyAV (cero Chromium, cero WebEngine)
try:
    from PyQt6.QtMultimedia import (
        QAudioFormat,
        QAudioOutput,
        QAudioSink,
        QMediaDevices,
        QMediaPlayer,
        QVideoSink,
    )
    MULTIMEDIA_AVAILABLE = True
    VIDEO_SINK_AVAILABLE = True
    AUDIO_SINK_AVAILABLE = True
except Exception:
    AUDIO_SINK_AVAILABLE = False
    VIDEO_SINK_AVAILABLE = False
    try:
        from PyQt6.QtMultimedia import QAudioOutput, QMediaPlayer
        MULTIMEDIA_AVAILABLE = True
    except Exception:
        MULTIMEDIA_AVAILABLE = False

try:
    from PyQt6.QtMultimediaWidgets import QVideoWidget
    VIDEO_WIDGET_AVAILABLE = True
except Exception:
    VIDEO_WIDGET_AVAILABLE = False

from media_network import (
    CONFIG_FILE,
    DEFAULT_SOURCES,
    FFMPEG_BIN_DIR,
    HTTP_UA,
    JSON_SCHEMA_VERSION,
    LibraryStore,
    ThumbnailCache,
    _YtDlpSilentLogger,
    _build_bot_error_message,
    _get_cached_bot_error,
    _set_cached_bot_error,
    apply_ytdlp_auth_opts,
    clear_all_caches,
    ensure_storage_dirs,
    ensure_ytdlp_installed,
    extract_ytdlp_info_resilient,
    get_available_stream_qualities,
    get_cached_stream,
    get_cached_stream_pair,
    get_channel_profile,
    get_channel_url_from_video,
    get_channel_videos,
    get_related_videos,
    get_stream_user_agent,
    is_ytdlp_bot_error,
    parse_json_payload,
    prefetch_stream,
    resolve_playable_stream,
    resolve_playable_stream_pair,
    search_media,
    shutdown_media_network,
    stop_active_remux,
)


# =============================================================================
#  PALETAS ANDROID / GOOGLE MATERIAL YOU
# =============================================================================

ACCENT_PRESETS = {
    "blue": {
        "label": "Azul Google",
        "swatch": "#1A73E8",
        "light": {
            "primary": "#0B57D0",
            "primary_hover": "#0842A0",
            "on_primary": "#FFFFFF",
            "primary_container": "#D3E3FD",
            "on_primary_container": "#041E49",
            "surface": "#F8F9FF",
            "rail": "#EEF2FA",
            "surface_container": "#E9EEF8",
            "surface_container_high": "#DFE6F3",
            "card": "#FFFFFF",
            "on_surface": "#1B1E24",
            "on_surface_variant": "#4D5562",
            "outline_variant": "#D3DBE8",
            "danger": "#B3261E",
        },
        "dark": {
            "primary": "#A8C7FA",
            "primary_hover": "#C2E7FF",
            "on_primary": "#062E6F",
            "primary_container": "#004A77",
            "on_primary_container": "#C2E7FF",
            "surface": "#0F1116",
            "rail": "#151820",
            "surface_container": "#1D212B",
            "surface_container_high": "#262B38",
            "card": "#181C24",
            "on_surface": "#E5E8EE",
            "on_surface_variant": "#B4BCC9",
            "outline_variant": "#323947",
            "danger": "#F2B8B5",
        },
    },
    "violet": {
        "label": "Lavanda Pixel",
        "swatch": "#7B61FF",
        "light": {
            "primary": "#6750A4",
            "primary_hover": "#4F378B",
            "on_primary": "#FFFFFF",
            "primary_container": "#EADDFF",
            "on_primary_container": "#21005D",
            "surface": "#FCF8FF",
            "rail": "#F2ECF9",
            "surface_container": "#ECE6F6",
            "surface_container_high": "#E3DCEE",
            "card": "#FFFFFF",
            "on_surface": "#1D1B20",
            "on_surface_variant": "#4F4958",
            "outline_variant": "#D8D0E3",
            "danger": "#B3261E",
        },
        "dark": {
            "primary": "#D0BCFF",
            "primary_hover": "#EADDFF",
            "on_primary": "#381E72",
            "primary_container": "#4F378B",
            "on_primary_container": "#EADDFF",
            "surface": "#121017",
            "rail": "#18151F",
            "surface_container": "#211D2A",
            "surface_container_high": "#2B2636",
            "card": "#1B1823",
            "on_surface": "#E6E1E5",
            "on_surface_variant": "#CAC4D0",
            "outline_variant": "#3A3444",
            "danger": "#F2B8B5",
        },
    },
    "emerald": {
        "label": "Esmeralda",
        "swatch": "#0F9D58",
        "light": {
            "primary": "#0B7A4B",
            "primary_hover": "#085C38",
            "on_primary": "#FFFFFF",
            "primary_container": "#C4EED0",
            "on_primary_container": "#072711",
            "surface": "#F5FBF7",
            "rail": "#EAF4EE",
            "surface_container": "#E3EFE7",
            "surface_container_high": "#D8E8DD",
            "card": "#FFFFFF",
            "on_surface": "#171D19",
            "on_surface_variant": "#435248",
            "outline_variant": "#C9DACF",
            "danger": "#B3261E",
        },
        "dark": {
            "primary": "#7CDCA7",
            "primary_hover": "#A8ECC5",
            "on_primary": "#00391F",
            "primary_container": "#00522F",
            "on_primary_container": "#C4EED0",
            "surface": "#0E1410",
            "rail": "#141C17",
            "surface_container": "#1B251F",
            "surface_container_high": "#243129",
            "card": "#171F1A",
            "on_surface": "#E0E6E2",
            "on_surface_variant": "#B4C2B9",
            "outline_variant": "#313F36",
            "danger": "#F2B8B5",
        },
    },
    "coral": {
        "label": "Coral cálido",
        "swatch": "#E56B4E",
        "light": {
            "primary": "#B6402B",
            "primary_hover": "#8F2A18",
            "on_primary": "#FFFFFF",
            "primary_container": "#FFDAD3",
            "on_primary_container": "#3F0B04",
            "surface": "#FFF8F6",
            "rail": "#F9EEEB",
            "surface_container": "#F4E7E3",
            "surface_container_high": "#ECDBD6",
            "card": "#FFFFFF",
            "on_surface": "#231917",
            "on_surface_variant": "#5C4742",
            "outline_variant": "#E2CFC9",
            "danger": "#B3261E",
        },
        "dark": {
            "primary": "#FFB4A4",
            "primary_hover": "#FFDAD3",
            "on_primary": "#69180B",
            "primary_container": "#8F2A18",
            "on_primary_container": "#FFDAD3",
            "surface": "#16100E",
            "rail": "#1E1614",
            "surface_container": "#271E1B",
            "surface_container_high": "#332723",
            "card": "#211917",
            "on_surface": "#EDE0DC",
            "on_surface_variant": "#CAB7B2",
            "outline_variant": "#443632",
            "danger": "#F2B8B5",
        },
    },
    "blackpink": {
        "label": "BLACKPINK",
        "swatch": "#FF4FA3",
        "light": {
            "primary": "#C2185B",
            "primary_hover": "#9C1048",
            "on_primary": "#FFFFFF",
            "primary_container": "#FFD6E7",
            "on_primary_container": "#3E001C",
            "surface": "#FFF7FA",
            "rail": "#FCEBF2",
            "surface_container": "#F7E2EC",
            "surface_container_high": "#F0D3E1",
            "card": "#FFFFFF",
            "on_surface": "#1A0C12",
            "on_surface_variant": "#5C404D",
            "outline_variant": "#E5C6D4",
            "danger": "#B3261E",
        },
        "dark": {
            "primary": "#FF6EB4",
            "primary_hover": "#FF98C9",
            "on_primary": "#1A0010",
            "primary_container": "#3D0A25",
            "on_primary_container": "#FFC2DF",
            "surface": "#000000",
            "rail": "#000000",
            "surface_container": "#0D0D10",
            "surface_container_high": "#17171D",
            "card": "#070709",
            "on_surface": "#FCEEF4",
            "on_surface_variant": "#C4ABB6",
            "outline_variant": "#2B1922",
            "danger": "#FF6B6B",
        },
    },
}


# =============================================================================
#  ICONOS VECTORIALES MATERIAL SYMBOLS
# =============================================================================

SVG_ICONS = {
    "home": '<path d="M10 20v-6h4v6h5v-8h3L12 3 2 12h3v8z"/>',
    "arrow_back": '<path d="M20 11H7.83l5.59-5.59L12 4l-8 8 8 8 1.41-1.41L7.83 13H20v-2z"/>',
    "music_note": '<path d="M12 3v10.55A4 4 0 1 0 14 17V7h4V3h-6z"/>',
    "play_circle": '<path d="M12 2a10 10 0 1 0 0 20 10 10 0 0 0 0-20zm-2 14.5v-9l6 4.5-6 4.5z"/>',
    "play": '<path d="M8 5v14l11-7z"/>',
    "pause": '<path d="M6 19h4V5H6v14zm8-14v14h4V5h-4z"/>',
    "skip_prev": '<path d="M6 6h2v12H6zm3.5 6 8.5 6V6z"/>',
    "skip_next": '<path d="M6 18l8.5-6L6 6v12zM16 6v12h2V6h-2z"/>',
    "shuffle": '<path d="M10.59 9.17 5.41 4 4 5.41l5.17 5.17 1.42-1.41zM14.5 4l2.04 2.04L4 18.59 5.41 20 17.96 7.46 20 9.5V4h-5.5zm.33 9.41-1.41 1.41 3.13 3.13L14.5 20H20v-5.5l-2.04 2.04-3.13-3.13z"/>',
    "repeat": '<path d="M7 7h10v3l4-4-4-4v3H5v6h2V7zm10 10H7v-3l-4 4 4 4v-3h12v-6h-2v4z"/>',
    "fullscreen": '<path d="M7 14H5v5h5v-2H7v-3zm-2-4h2V7h3V5H5v5zm12 7h-3v2h5v-5h-2v3zM14 5v2h3v3h2V5h-5z"/>',
    "fullscreen_exit": '<path d="M5 16h3v3h2v-5H5v2zm3-8H5v2h5V5H8v3zm6 11h2v-3h3v-2h-5v5zm2-11V5h-2v5h5V8h-3z"/>',
    "headphones": '<path d="M12 3a9 9 0 0 0-9 9v7a3 3 0 0 0 3 3h3v-8H5v-2a7 7 0 0 1 14 0v2h-4v8h3a3 3 0 0 0 3-3v-7a9 9 0 0 0-9-9z"/>',
    "graphic_eq": '<path d="M7 18h2V6H7v12zm4 4h2V2h-2v20zm-8-8h2v-4H3v4zm12 4h2V6h-2v12zm4-8v4h2v-4h-2z"/>',
    "disc": '<path d="M12 2a10 10 0 1 0 0 20 10 10 0 0 0 0-20zm0 14.5a4.5 4.5 0 1 1 0-9 4.5 4.5 0 0 1 0 9zm0-5.5a1 1 0 1 0 0 2 1 1 0 0 0 0-2z"/>',
    "movie": '<path d="M18 4l2 4h-3l-2-4h-2l2 4h-3l-2-4H8l2 4H7L5 4H4a2 2 0 0 0-2 2v12a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2V4h-4z"/>',
    "globe": '<path d="M12 2a10 10 0 1 0 0 20 10 10 0 0 0 0-20zm6.93 6h-2.95a15.7 15.7 0 0 0-1.38-3.56A8.03 8.03 0 0 1 18.93 8zM12 4.04c.83 1.2 1.48 2.53 1.91 3.96h-3.82c.43-1.43 1.08-2.76 1.91-3.96zM4.26 14a7.8 7.8 0 0 1 0-4h3.38a16.5 16.5 0 0 0 0 4H4.26zm.81 2h2.95c.32 1.25.78 2.45 1.38 3.56A8 8 0 0 1 5.07 16zM8.02 8H5.07a8 8 0 0 1 4.33-3.56A15.7 15.7 0 0 0 8.02 8zM12 19.96c-.83-1.2-1.48-2.53-1.91-3.96h3.82c-.43 1.43-1.08 2.76-1.91 3.96zM14.34 14H9.66a14.5 14.5 0 0 1 0-4h4.68a14.5 14.5 0 0 1 0 4zm.26 5.56c.6-1.11 1.06-2.31 1.38-3.56h2.95a8 8 0 0 1-4.33 3.56zM16.36 14a16.5 16.5 0 0 0 0-4h3.38a7.8 7.8 0 0 1 0 4h-3.38z"/>',
    "add": '<path d="M19 13h-6v6h-2v-6H5v-2h6V5h2v6h6v2z"/>',
    "search": '<path d="M15.5 14h-.79l-.28-.27A6.47 6.47 0 0 0 16 9.5 6.5 6.5 0 1 0 9.5 16c1.61 0 3.09-.59 4.23-1.57l.27.28v.79l5 5 1.49-1.49-5-5zm-6 0C7.01 14 5 11.99 5 9.5S7.01 5 9.5 5 14 7.01 14 9.5 11.99 14 9.5 14z"/>',
    "sun": '<path d="M6.76 4.84l-1.8-1.79-1.41 1.41 1.79 1.79 1.42-1.41zM4 10.5H1v2h3v-2zm9-9.95h-2V3.5h2V.55zm7.45 3.91l-1.41-1.41-1.79 1.79 1.41 1.41 1.79-1.79zm-3.21 13.7l1.79 1.8 1.41-1.41-1.8-1.79-1.4 1.4zM20 10.5v2h3v-2h-3zm-8-5a6 6 0 1 0 0 12 6 6 0 0 0 0-12zm-1 16.95h2V19.5h-2v2.95zm-7.45-3.91l1.41 1.41 1.79-1.8-1.41-1.41-1.79 1.8z"/>',
    "moon": '<path d="M12.3 4.9c.4-.2.6-.7.5-1.1-.1-.4-.5-.8-1-.8-5.1.1-9.3 4.3-9.3 9.5 0 5.2 4.3 9.5 9.5 9.5 4.2 0 7.7-2.7 9-6.5.2-.5 0-1-.5-1.2-.4-.2-.9-.1-1.2.3-1.1 1.3-2.7 2.2-4.6 2.2-3.3 0-6-2.7-6-6 0-2.5 1.5-4.6 3.6-5.9z"/>',
    "settings": '<path d="M19.14 12.94c.04-.31.06-.63.06-.94s-.02-.63-.06-.94l2.03-1.58a.5.5 0 0 0 .12-.61l-1.92-3.32a.5.5 0 0 0-.59-.22l-2.39.96a7.1 7.1 0 0 0-1.62-.94l-.36-2.54a.49.49 0 0 0-.48-.41h-3.84a.49.49 0 0 0-.48.41l-.36 2.54c-.59.24-1.13.56-1.62.94l-2.39-.96a.5.5 0 0 0-.59.22L2.74 8.87a.5.5 0 0 0 .12.61l2.03 1.58c-.04.31-.06.63-.06.94s.02.63.06.94l-2.03 1.58a.5.5 0 0 0-.12.61l1.92 3.32c.12.22.37.3.59.22l2.39-.96c.5.38 1.03.7 1.62.94l.36 2.54c.05.24.24.41.48.41h3.84c.24 0 .44-.17.48-.41l.36-2.54c.59-.24 1.13-.56 1.62-.94l2.39.96c.22.08.47 0 .59-.22l1.92-3.32a.5.5 0 0 0-.12-.61l-2.01-1.58zM12 15.6A3.6 3.6 0 1 1 12 8.4a3.6 3.6 0 0 1 0 7.2z"/>',
    "volume_up": '<path d="M3 9v6h4l5 5V4L7 9H3zm13.5 3A4.5 4.5 0 0 0 14 7.97v8.05c1.48-.73 2.5-2.25 2.5-4.02zM14 3.23v2.06c2.89.86 5 3.54 5 6.71s-2.11 5.85-5 6.71v2.06c4.01-.91 7-4.49 7-8.77s-2.99-7.86-7-8.77z"/>',
    "volume_off": '<path d="M16.5 12A4.5 4.5 0 0 0 14 7.97v2.21l2.45 2.45c.03-.2.05-.41.05-.63zm2.5 0c0 .94-.2 1.82-.54 2.64l1.51 1.51A8.8 8.8 0 0 0 21 12c0-4.28-2.99-7.86-7-8.77v2.06c2.89.86 5 3.54 5 6.71zM4.27 3L3 4.27 7.73 9H3v6h4l5 5v-6.73l4.25 4.25c-.67.52-1.42.93-2.25 1.18v2.06a8.99 8.99 0 0 0 3.69-1.81L19.73 21 21 19.73l-9-9L4.27 3zM12 4L9.91 6.09 12 8.18V4z"/>',
    "open_external": '<path d="M19 19H5V5h7V3H5a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2v-7h-2v7zM14 3v2h3.59l-9.83 9.83 1.41 1.41L19 6.41V10h2V3h-7z"/>',
    "sparkle": '<path d="M12 2l2.1 6.4L20.5 10l-6.4 2.1L12 18.5l-2.1-6.4L3.5 10l6.4-1.6L12 2zM19 15l1.1 3L23 19l-2.9 1.1L19 23l-1.1-2.9L15 19l2.9-1L19 15z"/>',
    "download": '<path d="M5 20h14v-2H5v2zM19 9h-4V3H9v6H5l7 7 7-7z"/>',
    "folder_open": '<path d="M20 6h-8l-2-2H4a2 2 0 0 0-2 2v12a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2V8a2 2 0 0 0-2-2zm0 12H4V8h16v10z"/>',
    "heart": '<path d="M12 21.35l-1.45-1.32C5.4 15.36 2 12.28 2 8.5 2 5.42 4.42 3 7.5 3c1.74 0 3.41.81 4.5 2.09C13.09 3.81 14.76 3 16.5 3 19.58 3 22 5.42 22 8.5c0 3.78-3.4 6.86-8.55 11.54L12 21.35z"/>',
    "heart_outline": '<path d="M16.5 3c-1.74 0-3.41.81-4.5 2.09C10.91 3.81 9.24 3 7.5 3 4.42 3 2 5.42 2 8.5c0 3.78 3.4 6.86 8.55 11.54L12 21.35l1.45-1.32C18.6 15.36 22 12.28 22 8.5 22 5.42 19.58 3 16.5 3zm-4.4 15.55l-.1.1-.1-.1C7.14 14.24 4 11.39 4 8.5 4 6.5 5.5 5 7.5 5c1.54 0 3.04.99 3.57 2.36h1.87C13.46 5.99 14.96 5 16.5 5c2 0 3.5 1.5 3.5 3.5 0 2.89-3.14 5.74-7.9 10.05z"/>',
    "history": '<path d="M13 3a9 9 0 0 0-9 9H1l3.89 3.89.07.14L9 12H6c0-3.87 3.13-7 7-7s7 3.13 7 7-3.13 7-7 7a6.98 6.98 0 0 1-4.95-2.05l-1.41 1.41A8.95 8.95 0 0 0 13 21a9 9 0 0 0 0-18zm-1 5v5l4.28 2.54.72-1.21-3.5-2.08V8H12z"/>',
    "code": '<path d="M9.4 16.6L4.8 12l4.6-4.6L8 6l-6 6 6 6 1.4-1.4zm5.2 0l4.6-4.6-4.6-4.6L16 6l6 6-6 6-1.4-1.4z"/>',
    "queue": '<path d="M15 6H3v2h12V6zm0 4H3v2h12v-2zM3 16h8v-2H3v2zM17 6v8.18c-.31-.11-.65-.18-1-.18-1.66 0-3 1.34-3 3s1.34 3 3 3 3-1.34 3-3V8h3V6h-5z"/>',
    "close": '<path d="M19 6.41L17.59 5 12 10.59 6.41 5 5 6.41 10.59 12 5 17.59 6.41 19 12 13.41 17.59 19 19 17.59 13.41 12z"/>',
    "check_circle": '<path d="M12 2a10 10 0 1 0 0 20 10 10 0 0 0 0-20zm-2 15-5-5 1.41-1.41L10 14.17l7.59-7.59L19 8l-9 9z"/>',
    "error_outline": '<path d="M11 15h2v2h-2zm0-8h2v6h-2zm1-5a10 10 0 1 0 0 20 10 10 0 0 0 0-20zm0 18a8 8 0 1 1 0-16 8 8 0 0 1 0 16z"/>',
    "trash": '<path d="M6 19a2 2 0 0 0 2 2h8a2 2 0 0 0 2-2V7H6v12zM19 4h-3.5l-1-1h-5l-1 1H5v2h14V4z"/>',
    "menu": '<path d="M3 18h18v-2H3v2zm0-5h18v-2H3v2zm0-7v2h18V6H3z"/>',
    "layers": '<path d="M11.99 18.54l-7.37-5.73L3 14.07l9 7 9-7-1.63-1.27-7.38 5.74zM12 16l7.36-5.73L21 9l-9-7-9 7 1.63 1.27L12 16z"/>',
    "pip": '<path d="M19 7h-8v6h8V7zm2-4H3c-1.1 0-2 .9-2 2v14c0 1.1.9 2 2 2h18c1.1 0 2-.9 2-2V5c0-1.1-.9-2-2-2zm0 16H3V5h18v14z"/>',
}


def render_svg_pixmap(name: str, color: str, size: int = 24) -> QPixmap:
    path_data = SVG_ICONS.get(name, SVG_ICONS["globe"])
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" '
        f'width="{size}" height="{size}" fill="{color}">{path_data}</svg>'
    )
    renderer = QSvgRenderer(QByteArray(svg.encode("utf-8")))
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    renderer.render(painter)
    painter.end()
    return pixmap


def make_icon(name: str, color: str, size: int = 24) -> QIcon:
    return QIcon(render_svg_pixmap(name, color, size))


def make_badge_pixmap(icon_name: str, bg_hex: str, fg_hex: str = "#FFFFFF", size: int = 44, radius: int = 14) -> QPixmap:
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor(bg_hex))
    painter.drawRoundedRect(0, 0, size, size, radius, radius)
    icon_size = int(size * 0.52)
    inner = render_svg_pixmap(icon_name, fg_hex, icon_size)
    offset = (size - icon_size) // 2
    painter.drawPixmap(offset, offset, inner)
    painter.end()
    return pixmap


_PLATFORM_BADGE_SVGS: dict[str, str] = {
    "youtube": (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 28 20">'
        '<rect width="28" height="20" rx="5" fill="#FF0000"/>'
        '<polygon points="11,5.5 19.5,10 11,14.5" fill="#FFFFFF"/>'
        '</svg>'
    ),
    "yt_music": (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
        '<circle cx="12" cy="12" r="11" fill="#FF0033"/>'
        '<circle cx="12" cy="12" r="6.5" fill="none" stroke="#FFFFFF" stroke-width="1.5"/>'
        '<polygon points="10.2,8.8 15.8,12 10.2,15.2" fill="#FFFFFF"/>'
        '</svg>'
    ),
    "tiktok": (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
        '<rect width="24" height="24" rx="6" fill="#0B0B0F"/>'
        '<path d="M13.6 5.2v9.2a2.6 2.6 0 1 1-2-2.5V9.5a4.9 4.9 0 1 0 4.2 4.9V9.6c1 .7 2.1 1.1 3.3 1.1V8.4c-1.8-.1-3.2-1.5-3.4-3.2h-2.1z" fill="#25F4EE" transform="translate(-0.7,-0.6)"/>'
        '<path d="M13.6 5.2v9.2a2.6 2.6 0 1 1-2-2.5V9.5a4.9 4.9 0 1 0 4.2 4.9V9.6c1 .7 2.1 1.1 3.3 1.1V8.4c-1.8-.1-3.2-1.5-3.4-3.2h-2.1z" fill="#FE2C55" transform="translate(0.7,0.6)"/>'
        '<path d="M13.6 5.2v9.2a2.6 2.6 0 1 1-2-2.5V9.5a4.9 4.9 0 1 0 4.2 4.9V9.6c1 .7 2.1 1.1 3.3 1.1V8.4c-1.8-.1-3.2-1.5-3.4-3.2h-2.1z" fill="#FFFFFF"/>'
        '</svg>'
    ),
    "deezer": (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
        '<rect width="24" height="24" rx="6" fill="#A238FF"/>'
        '<rect x="5" y="13" width="2.4" height="5" rx="1" fill="#FFFFFF"/>'
        '<rect x="8.8" y="9" width="2.4" height="9" rx="1" fill="#FFFFFF"/>'
        '<rect x="12.6" y="6" width="2.4" height="12" rx="1" fill="#FFFFFF"/>'
        '<rect x="16.4" y="11" width="2.4" height="7" rx="1" fill="#FFFFFF"/>'
        '</svg>'
    ),
    "soundcloud": (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
        '<rect width="24" height="24" rx="6" fill="#FF5500"/>'
        '<path d="M11.6 16.4h6.3a2.7 2.7 0 0 0 .3-5.4 4.1 4.1 0 0 0-7.7-.8v6.2h1.1z" fill="#FFFFFF"/>'
        '<rect x="8" y="10.8" width="1.3" height="5.6" rx="0.6" fill="#FFFFFF"/>'
        '<rect x="5.7" y="12.2" width="1.3" height="4.2" rx="0.6" fill="#FFFFFF"/>'
        '</svg>'
    ),
    "itunes": (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
        '<rect width="24" height="24" rx="6" fill="#FA243C"/>'
        '<path d="M15.8 6.5v8.2a2.4 2.4 0 1 1-1.6-2.2V8.9l-4.9 1.1v5.9a2.4 2.4 0 1 1-1.6-2.2V8.7c0-.5.4-1 .9-1.1l6.1-1.3c.6-.1 1.1.3 1.1.9z" fill="#FFFFFF"/>'
        '</svg>'
    ),
    "podcasts": (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
        '<rect width="24" height="24" rx="6" fill="#8E44AD"/>'
        '<circle cx="12" cy="10.5" r="2.2" fill="#FFFFFF"/>'
        '<path d="M10.7 13.6h2.6l-.5 4.8h-1.6l-.5-4.8z" fill="#FFFFFF"/>'
        '<path d="M7.5 13.2a5.5 5.5 0 1 1 9 0" fill="none" stroke="#FFFFFF" stroke-width="1.5" stroke-linecap="round"/>'
        '</svg>'
    ),
    "dailymotion": (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
        '<rect width="24" height="24" rx="6" fill="#0066DC"/>'
        '<path d="M14.2 6h2.6v12h-2.5v-1a3.2 3.2 0 0 1-2.6 1.2c-2.4 0-4.1-1.9-4.1-4.5s1.7-4.5 4.1-4.5c1 0 1.9.4 2.5 1.1V6zm-2.1 5.4c-1.1 0-1.9.9-1.9 2.3s.8 2.3 1.9 2.3 1.9-.9 1.9-2.3-.8-2.3-1.9-2.3z" fill="#FFFFFF"/>'
        '</svg>'
    ),
    "radio": (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
        '<rect width="24" height="24" rx="6" fill="#00A896"/>'
        '<circle cx="12" cy="12" r="2" fill="#FFFFFF"/>'
        '<path d="M8.5 15.5a5 5 0 0 1 0-7M15.5 8.5a5 5 0 0 1 0 7M6 18a8.5 8.5 0 0 1 0-12M18 6a8.5 8.5 0 0 1 0 12" fill="none" stroke="#FFFFFF" stroke-width="1.6" stroke-linecap="round"/>'
        '</svg>'
    ),
    "audius": (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
        '<rect width="24" height="24" rx="6" fill="#CC0FE0"/>'
        '<polygon points="7.5,17 12,6.5 16.5,17 14,17 12,12 10,17" fill="#FFFFFF"/>'
        '</svg>'
    ),
    "mixcloud": (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
        '<rect width="24" height="24" rx="6" fill="#5000FF"/>'
        '<path d="M7.5 16h9a3 3 0 0 0 .5-5.9A4.2 4.2 0 0 0 9 9.5a3.2 3.2 0 0 0-1.5 6.5z" fill="#FFFFFF"/>'
        '</svg>'
    ),
    "archive": (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
        '<rect width="24" height="24" rx="6" fill="#455A64"/>'
        '<path d="M5 9l7-3.5L19 9H5zm1.5 2h2v5.5h-2V11zm4.5 0h2v5.5h-2V11zm4.5 0h2v5.5h-2V11zM5 17.5h14V19H5v-1.5z" fill="#FFFFFF"/>'
        '</svg>'
    ),
    "peertube": (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
        '<rect width="24" height="24" rx="6" fill="#211F20"/>'
        '<polygon points="6,5 12,9 6,13" fill="#F1680D"/>'
        '<polygon points="6,13 12,17 6,21" fill="#FFFFFF"/>'
        '<polygon points="12,9 18,13 12,17" fill="#F1680D"/>'
        '</svg>'
    ),
}
_PLATFORM_BADGE_CACHE: dict[tuple[str, int], QPixmap] = {}


def get_cached_platform_badge(platform_id: str, height: int = 20) -> QPixmap | None:
    key_raw = str(platform_id or "").strip().lower()
    if not key_raw or key_raw == "local":
        return None
    h = max(14, min(32, int(height)))
    cache_key = (key_raw, h)
    cached = _PLATFORM_BADGE_CACHE.get(cache_key)
    if cached is not None:
        return cached
    svg = _PLATFORM_BADGE_SVGS.get(key_raw)
    if svg is None:
        pm = make_badge_pixmap("globe", "#20242E", "#FFFFFF", h, max(4, h // 4))
        _PLATFORM_BADGE_CACHE[cache_key] = pm
        return pm
    w = int(round(h * 1.4)) if key_raw == "youtube" else h
    renderer = QSvgRenderer(QByteArray(svg.encode("utf-8")))
    pm = QPixmap(w, h)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    renderer.render(p)
    p.end()
    _PLATFORM_BADGE_CACHE[cache_key] = pm
    return pm


def stamp_platform_badge(pm: QPixmap, platform_id: str, badge_h: int = 18, margin: int = 6) -> QPixmap:
    badge = get_cached_platform_badge(platform_id, height=badge_h)
    if badge is None or badge.isNull() or pm.isNull():
        return pm
    out = QPixmap(pm)
    painter = QPainter(out)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor(0, 0, 0, 120))
    painter.drawRoundedRect(
        QRectF(float(margin - 2), float(margin - 2), float(badge.width() + 4), float(badge.height() + 4)),
        6.0,
        6.0,
    )
    painter.drawPixmap(margin, margin, badge)
    painter.end()
    return out


def round_pixmap(src: QPixmap, w: int, h: int, radius: int = 14) -> QPixmap:
    out = QPixmap(w, h)
    out.fill(Qt.GlobalColor.transparent)
    painter = QPainter(out)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    path = QPainterPath()
    path.addRoundedRect(0, 0, w, h, radius, radius)
    painter.setClipPath(path)
    scaled = src.scaled(
        w,
        h,
        Qt.AspectRatioMode.KeepAspectRatioByExpanding,
        Qt.TransformationMode.SmoothTransformation,
    )
    ox = (w - scaled.width()) // 2
    oy = (h - scaled.height()) // 2
    painter.drawPixmap(ox, oy, scaled)
    painter.end()
    return out


def make_rounded_mask(w: int, h: int, radius: float) -> QRegion:
    if w <= 2 or h <= 2 or radius <= 0.0:
        return QRegion()
    r = min(float(radius), w * 0.5, h * 0.5)
    bm = QBitmap(w, h)
    bm.fill(Qt.GlobalColor.color0)
    p = QPainter(bm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(Qt.GlobalColor.color1)
    p.drawRoundedRect(QRectF(0.0, 0.0, float(w), float(h)), r, r)
    p.end()
    return QRegion(bm)


# =============================================================================
#  CONFIGURACIÓN Y ESTILOS MATERIAL DESIGN 3
# =============================================================================

DEFAULT_HOME_WIDGETS = {
    "stats": True,
    "top_artist": True,
    "mixes": True,
    "badges": True,
    "dna": True,
    "top_artists": True,
    "subscriptions": True,
    "recent": True,
    "history_feed": True,
    "favorites": True,
    "genres": True,
    "sources": True,
}


class ConfigManager:
    def __init__(self):
        ensure_storage_dirs()
        self.data = {
            "theme": "dark",
            "accent": "blue",
            "results_per_search": 0,
            "stream_quality": "720p" if LOW_END_PC else "1080p",
            "media_backend": "auto",
            "download_sound": True,
            "autoplay_enabled": True,
            "pip_mode": "docked",
            "volume": 85,
            "custom_sources": [],
            "user_name": "",
            "home_widgets": dict(DEFAULT_HOME_WIDGETS),
        }
        self.load()

    def load(self):
        if CONFIG_FILE.exists():
            try:
                loaded = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    for key in (
                        "theme",
                        "accent",
                        "results_per_search",
                        "stream_quality",
                        "media_backend",
                        "download_sound",
                        "autoplay_enabled",
                        "pip_mode",
                        "volume",
                        "custom_sources",
                        "user_name",
                        "home_widgets",
                    ):
                        if key in loaded:
                            if key == "home_widgets" and isinstance(loaded[key], dict):
                                merged = dict(DEFAULT_HOME_WIDGETS)
                                for wk in DEFAULT_HOME_WIDGETS:
                                    if wk in loaded[key]:
                                        merged[wk] = bool(loaded[key][wk])
                                self.data[key] = merged
                            elif key == "user_name":
                                self.data[key] = str(loaded[key] or "").strip()[:32]
                            else:
                                self.data[key] = loaded[key]
            except Exception:
                pass

    def save(self):
        try:
            CONFIG_FILE.write_text(
                json.dumps(self.data, indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
        except Exception:
            pass

    @property
    def all_sources(self) -> list[dict]:
        return [
            s for s in (DEFAULT_SOURCES + self.data.get("custom_sources", []))
            if str(s.get("id") or "").lower() != "all"
            and "mi red" not in str(s.get("name") or "").lower()
            and "mi red" not in str(s.get("full_name") or "").lower()
        ]


class ResponsiveMetrics:
    """Proportional UI sizing helper from 640x480 up to 4K (3840x2160) across DPI scales."""

    def __init__(self, width: int, height: int, dpi_ratio: float = 1.0):
        self.width = max(640, int(width))
        self.height = max(480, int(height))
        self.dpi_ratio = max(1.0, float(dpi_ratio or 1.0))
        # Derive comfortable logical scale factor bounded for legibility at 640x480 and 4K
        base_w = self.width / 1320.0
        base_h = self.height / 840.0
        raw = min(base_w, base_h)
        if self.width >= 2400:
            raw = max(raw, 1.18)
        elif self.width >= 1800:
            raw = max(raw, 1.04)
        self.scale = max(0.76, min(1.38, raw))
        self.is_compact = self.width < 900
        self.is_tiny = self.width < 760
        self.is_player_stacked = self.width < 960

    def px(self, base: float, lo: int | None = None, hi: int | None = None) -> int:
        val = int(round(float(base) * self.scale))
        if lo is not None:
            val = max(int(lo), val)
        if hi is not None:
            val = min(int(hi), val)
        return val

    def pt(self, base: float, lo: float = 8.0, hi: float = 26.0) -> int:
        return max(int(round(lo)), min(int(round(hi)), int(round(float(base) * self.scale))))

    @property
    def rail_width(self) -> int:
        if self.is_tiny:
            return 56
        if self.is_compact:
            return 64
        return self.px(78, lo=72, hi=104)

    @property
    def show_rail_labels(self) -> bool:
        return not self.is_tiny

    @property
    def top_bar_height(self) -> int:
        return self.px(66, lo=52, hi=84)

    @property
    def mini_player_height(self) -> int:
        return self.px(68, lo=56, hi=86)

    @property
    def feed_cols(self) -> int:
        if self.width >= 2200:
            return 6
        if self.width >= 1700:
            return 5
        if self.width >= 1220:
            return 4
        if self.width >= 880:
            return 3
        if self.width >= 600:
            return 2
        return 1

    @property
    def home_source_cols(self) -> int:
        if self.width >= 1900:
            return 4
        if self.width >= 1040:
            return 3
        if self.width >= 720:
            return 2
        return 1

    @property
    def home_mood_cols(self) -> int:
        if self.width >= 1900:
            return 4
        if self.width >= 1040:
            return 3
        if self.width >= 720:
            return 2
        return 1

    @property
    def home_stat_cols(self) -> int:
        if self.width >= 1080:
            return 4
        if self.width >= 680:
            return 2
        return 1

    @property
    def home_recent_cols(self) -> int:
        if self.width >= 1100:
            return 4
        if self.width >= 760:
            return 2
        return 1

    @property
    def card_min_width(self) -> int:
        if self.is_tiny:
            return 170
        if self.is_compact:
            return 190
        return self.px(220, lo=190, hi=290)

    @property
    def queue_panel_width(self) -> int:
        if self.width >= 2400:
            return 480
        if self.width >= 1800:
            return 440
        if self.width >= 1500:
            return 406
        if self.width >= 1180:
            return 368
        return 330


def _active_available_geometry(widget: QWidget | None = None) -> QRect:
    screen = None
    if widget is not None:
        try:
            screen = widget.screen()
        except Exception:
            screen = None
    if screen is None:
        screen = QApplication.primaryScreen()
    if screen is not None:
        return screen.availableGeometry()
    return QRect(0, 0, 1280, 720)


def _make_dialog_responsive(
    dialog: QDialog,
    content_widget: QWidget,
    preferred_w: int = 520,
    preferred_h: int = 520,
    parent: QWidget | None = None,
) -> None:
    """Wrap dialog content in a resizable QScrollArea clamped to 88% of active screen."""
    outer = QVBoxLayout(dialog)
    outer.setContentsMargins(0, 0, 0, 0)
    outer.setSpacing(0)

    scroll = QScrollArea(dialog)
    scroll.setWidgetResizable(True)
    scroll.setFrameShape(QFrame.Shape.NoFrame)
    scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
    scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
    scroll.setWidget(content_widget)
    outer.addWidget(scroll, 1)

    avail = _active_available_geometry(parent or dialog)
    max_w = max(320, int(avail.width() * 0.90))
    max_h = max(280, int(avail.height() * 0.88))
    dialog.setMaximumSize(max_w, max_h)
    dialog.setMinimumSize(min(300, max_w), min(220, max_h))

    hint = content_widget.sizeHint()
    target_w = min(max_w, max(min(preferred_w, max_w), hint.width() + 24))
    target_h = min(max_h, max(min(preferred_h, max_h), hint.height() + 24))
    dialog.resize(target_w, target_h)

    if parent is not None and parent.isVisible():
        pg = parent.frameGeometry()
        x = max(avail.left() + 8, min(avail.right() - target_w - 8, pg.center().x() - target_w // 2))
        y = max(avail.top() + 8, min(avail.bottom() - target_h - 8, pg.center().y() - target_h // 2))
        dialog.move(x, y)


_NIKI_WINDOW_ICON_CACHE: QIcon | None = None


def _find_niki_logo_png_path() -> Path | None:
    candidates: list[Path] = []
    for rel in ("recursos/logo/Niki.png", "recursos/logo/niki.png"):
        try:
            candidates.append(resource_path(rel))
        except Exception:
            pass
        try:
            candidates.append(Path(__file__).resolve().parent / rel)
        except Exception:
            pass
    for cand in candidates:
        if cand.is_file():
            return cand
    for base_dir in (
        Path(__file__).resolve().parent / "recursos" / "logo",
        resource_path("recursos/logo"),
    ):
        try:
            if base_dir.is_dir():
                pngs = sorted(p for p in base_dir.iterdir() if p.is_file() and p.suffix.lower() == ".png")
                if pngs:
                    return pngs[0]
        except Exception:
            continue
    return None


def load_niki_window_icon() -> QIcon:
    """Load Niki's window & taskbar icon from recursos/logo/Niki.png with multi-size scaling."""
    global _NIKI_WINDOW_ICON_CACHE
    if _NIKI_WINDOW_ICON_CACHE is not None and not _NIKI_WINDOW_ICON_CACHE.isNull():
        return _NIKI_WINDOW_ICON_CACHE

    logo_path = _find_niki_logo_png_path()
    if logo_path is not None:
        raw = QPixmap(str(logo_path))
        if not raw.isNull():
            icon = QIcon()
            for sz in (16, 24, 32, 48, 64, 128, 256):
                canvas = QPixmap(sz, sz)
                canvas.fill(Qt.GlobalColor.transparent)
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
                painter.drawPixmap(ox, oy, scaled)
                painter.end()
                icon.addPixmap(canvas)
            if not icon.isNull():
                _NIKI_WINDOW_ICON_CACHE = icon
                return icon

    for rel in ("assets/niki.ico", "assets/niki.png"):
        try:
            p = resource_path(rel)
            if p.is_file():
                ic = QIcon(str(p))
                if not ic.isNull():
                    _NIKI_WINDOW_ICON_CACHE = ic
                    return ic
        except Exception:
            pass
    fallback = make_icon("play_circle", "#6D28D9", 64)
    _NIKI_WINDOW_ICON_CACHE = fallback
    return fallback


_NIKI_BRAND_LOGO_CACHE: dict[int, QPixmap] = {}


def load_niki_brand_logo(size: int = 44, fallback_color: str = "#A8C7FA") -> QPixmap:
    sz = max(24, int(size))
    cached = _NIKI_BRAND_LOGO_CACHE.get(sz)
    if cached is not None and not cached.isNull():
        return cached

    candidates: list[Path] = []
    for rel in ("recursos/logo/Niki.png", "recursos/logo/niki.png"):
        try:
            candidates.append(resource_path(rel))
        except Exception:
            pass
        try:
            candidates.append(Path(__file__).resolve().parent / rel)
        except Exception:
            pass

    logo_path: Path | None = None
    for cand in candidates:
        if cand.is_file():
            logo_path = cand
            break

    if logo_path is None:
        for base_dir in (
            Path(__file__).resolve().parent / "recursos" / "logo",
            resource_path("recursos/logo"),
        ):
            try:
                if base_dir.is_dir():
                    pngs = sorted(p for p in base_dir.iterdir() if p.is_file() and p.suffix.lower() == ".png")
                    if pngs:
                        logo_path = pngs[0]
                        break
            except Exception:
                continue

    if logo_path is not None:
        raw = QPixmap(str(logo_path))
        if not raw.isNull():
            icon_px = max(20, int(round(sz * 0.88)))
            hi_px = icon_px * 2
            scaled = raw.scaled(
                hi_px,
                hi_px,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            scaled.setDevicePixelRatio(2.0)
            _NIKI_BRAND_LOGO_CACHE[sz] = scaled
            return scaled

    return render_svg_pixmap("home", fallback_color, int(round(sz * 0.60)))


def get_palette(theme: str, accent: str) -> dict:
    preset = ACCENT_PRESETS.get(accent, ACCENT_PRESETS["blue"])
    return preset["dark" if theme == "dark" else "light"]


def build_stylesheet(p: dict, scale: float = 1.0) -> str:
    s = max(0.80, min(1.32, float(scale)))
    is_amoled = str(p.get("surface") or "").lower() == "#000000"
    rail_border = f"1px solid {p['outline_variant']}" if is_amoled else "none"
    card_border = f"1px solid {p['outline_variant']}" if is_amoled else "0px solid transparent"

    def _px(v: float, lo: int = 1) -> int:
        return max(lo, int(round(v * s)))

    return f"""
    QMainWindow, QDialog {{
        background-color: {p['surface']};
        color: {p['on_surface']};
        font-family: "Google Sans", "Google Sans Text", "Roboto", "Segoe UI Variable", "Segoe UI", "Ubuntu", "Noto Sans", sans-serif;
    }}
    QLabel {{
        background: transparent;
        color: {p['on_surface']};
    }}
    #NavRail {{
        background-color: {p['rail']};
        border-right: {rail_border};
    }}
    #NavRail QScrollBar:vertical {{
        width: 0px;
        background: transparent;
    }}
    #RailItemsContainer, #FeedContainer, #PlayerContainer, #QueueContainer {{
        background-color: transparent;
    }}
    #TopBar {{
        background-color: {p['surface']};
        border-bottom: none;
    }}
    #MiniPlayerBar {{
        background-color: {p['surface_container']};
        border-top: none;
    }}
    #DownloadBar {{
        background-color: {p['surface_container_high']};
        border: none;
        border-radius: 16px;
    }}
    #HeroSearchBox {{
        background-color: {p['surface_container']};
        border: 0px solid transparent;
        border-radius: 24px;
    }}
    #HeroSearchBox:hover {{
        background-color: {p['surface_container_high']};
    }}
    #HeroSearchInput {{
        background: transparent;
        border: 0px solid transparent;
        font-size: {_px(14, 11)}px;
        font-weight: 500;
        color: {p['on_surface']};
        padding: {_px(4, 2)}px {_px(8, 4)}px;
    }}
    #PlayerControlsCard {{
        background-color: {p['surface_container']};
        border: 0px solid transparent;
        border-radius: 26px;
    }}
    #QueuePanel {{
        background-color: {p['surface_container']};
        border: 0px solid transparent;
        border-radius: 26px;
    }}
    #SegmentedTrack {{
        background-color: {p['surface_container_high']};
        border: 0px solid transparent;
        border-radius: 20px;
    }}
    #VideoStage {{
        background-color: transparent;
        border: 0px solid transparent;
        border-radius: 0px;
        margin: 0px;
        padding: 0px;
    }}
    #AudioStage {{
        background-color: {p['surface_container']};
        border-radius: 26px;
        border: 0px solid transparent;
    }}
    QToolButton[class="IconBtn"] {{
        background-color: transparent;
        border: 0px solid transparent;
        border-radius: {_px(19, 14)}px;
        min-width: {_px(38, 28)}px;
        min-height: {_px(38, 28)}px;
        max-width: {_px(38, 28)}px;
        max-height: {_px(38, 28)}px;
    }}
    QToolButton[class="IconBtn"]:hover {{
        background-color: {p['surface_container_high']};
    }}
    QToolButton[class="IconBtn"]:pressed {{
        background-color: {p['primary_container']};
    }}
    QToolButton[class="IconBtn"][active="true"] {{
        background-color: {p['primary_container']};
    }}
    QToolButton[class="PlayMainBtn"] {{
        background-color: {p['primary']};
        border: 0px solid transparent;
        border-radius: 22px;
        min-width: 54px;
        min-height: 54px;
        max-width: 54px;
        max-height: 54px;
    }}
    QToolButton[class="PlayMainBtn"]:hover {{
        background-color: {p['primary_hover']};
    }}
    QToolButton[class="PlayMiniBtn"] {{
        background-color: {p['primary']};
        border: 0px solid transparent;
        border-radius: 18px;
        min-width: 42px;
        min-height: 42px;
        max-width: 42px;
        max-height: 42px;
    }}
    QToolButton[class="PlayMiniBtn"]:hover {{
        background-color: {p['primary_hover']};
    }}
    QPushButton[class="FilledBtn"] {{
        background-color: {p['primary']};
        color: {p['on_primary']};
        border: 0px solid transparent;
        border-radius: 18px;
        min-height: 36px;
        padding: 0px 20px;
        font-size: 12px;
        font-weight: 700;
        outline: 0;
    }}
    QPushButton[class="FilledBtn"]:hover {{
        background-color: {p['primary_hover']};
    }}
    QPushButton[class="FilledBtn"]:disabled {{
        background-color: {p['surface_container_high']};
        color: {p['on_surface_variant']};
    }}
    QPushButton[class="TonalBtn"] {{
        background-color: {p['primary_container']};
        color: {p['on_primary_container']};
        border: 0px solid transparent;
        border-radius: 18px;
        min-height: 36px;
        padding: 0px 18px;
        font-size: 12px;
        font-weight: 700;
        outline: 0;
    }}
    QPushButton[class="TonalBtn"]:hover {{
        background-color: {p['primary']};
        color: {p['on_primary']};
    }}
    QPushButton[class="OutlineBtn"] {{
        background-color: {p['surface_container_high']};
        color: {p['on_surface']};
        border: 0px solid transparent;
        border-radius: 17px;
        min-height: 34px;
        padding: 0px 16px;
        font-size: 12px;
        font-weight: 600;
        outline: 0;
    }}
    QPushButton[class="OutlineBtn"]:hover {{
        background-color: {p['primary_container']};
        color: {p['on_primary_container']};
    }}
    QPushButton[class="FilterChip"] {{
        background-color: {p['surface_container']};
        color: {p['on_surface_variant']};
        border: 0px solid transparent;
        border-radius: 16px;
        min-height: 32px;
        padding: 0px 15px;
        font-size: 12px;
        font-weight: 600;
        outline: 0;
    }}
    QPushButton[class="FilterChip"]:hover {{
        background-color: {p['surface_container_high']};
        color: {p['on_surface']};
    }}
    QPushButton[class="FilterChip"]:checked {{
        background-color: {p['primary_container']};
        color: {p['on_primary_container']};
        border: 0px solid transparent;
        font-weight: 700;
    }}
    #SegmentedTrack QPushButton[class="FilterChip"] {{
        background-color: transparent;
        color: {p['on_surface_variant']};
        border: 0px solid transparent;
        border-radius: 16px;
        min-height: 32px;
        max-height: 32px;
        padding: 0px 14px;
        font-size: 12px;
        font-weight: 600;
        outline: 0;
    }}
    #SegmentedTrack QPushButton[class="FilterChip"]:hover {{
        color: {p['on_surface']};
    }}
    #SegmentedTrack QPushButton[class="FilterChip"]:checked {{
        background-color: {p['primary_container']};
        color: {p['on_primary_container']};
        border: 0px solid transparent;
        font-weight: 700;
    }}
    QFrame#MediaCard {{
        background-color: {p['surface_container']};
        border: {card_border};
        border-radius: 24px;
    }}
    QFrame#MediaCard:hover {{
        background-color: {p['surface_container_high']};
        border: 1px solid {p['primary']};
    }}
    QFrame#QueueCard {{
        background-color: transparent;
        border: 0px solid transparent;
        border-radius: 16px;
    }}
    QFrame#QueueCard:hover {{
        background-color: {p['surface_container_high']};
    }}
    QFrame#QueueCard[active="true"] {{
        background-color: {p['primary_container']};
        border: 0px solid transparent;
        border-radius: 16px;
    }}
    QFrame#InfoBanner {{
        background-color: {p['primary_container']};
        border-radius: 18px;
        border: 0px solid transparent;
    }}
    QFrame#ChannelBanner {{
        background-color: {p['surface_container']};
        border: 0px solid transparent;
        border-radius: 22px;
    }}
    QFrame#DownloadCard {{
        background-color: {p['surface_container']};
        border: 0px solid transparent;
        border-radius: 22px;
    }}
    QFrame#DownloadCard:hover {{
        background-color: {p['surface_container_high']};
        border: 1px solid {p['primary']};
    }}
    QLabel#SectionTitle {{
        font-size: {_px(26, 18)}px;
        font-weight: 700;
        color: {p['on_surface']};
    }}
    QLabel#PlayerTitle {{
        font-size: {_px(20, 14)}px;
        font-weight: 700;
        color: {p['on_surface']};
    }}
    QLabel#SubTitle {{
        font-size: {_px(12, 10)}px;
        color: {p['on_surface_variant']};
    }}
    QLabel#CardTitle {{
        font-size: {_px(13, 11)}px;
        font-weight: 700;
        color: {p['on_surface']};
    }}
    QLabel#CardDesc {{
        font-size: {_px(11, 9)}px;
        color: {p['on_surface_variant']};
    }}
    QLabel#CategoryPill {{
        background-color: {p['surface_container_high']};
        color: {p['on_surface_variant']};
        border-radius: 10px;
        padding: 3px 9px;
        font-size: 10px;
        font-weight: 700;
    }}
    QLabel#StatusText {{
        color: {p['on_surface_variant']};
        font-size: 11px;
        font-weight: 500;
    }}
    QProgressBar#LoadProgress, QProgressBar#DownloadProgress {{
        background-color: {p['surface_container_high']};
        border: none;
        border-radius: 3px;
        max-height: 5px;
        min-height: 5px;
    }}
    QProgressBar#LoadProgress::chunk, QProgressBar#DownloadProgress::chunk {{
        background-color: {p['primary']};
        border-radius: 3px;
    }}
    QLineEdit[class="M3Input"] {{
        background-color: {p['surface_container_high']};
        color: {p['on_surface']};
        border: 0px solid transparent;
        border-radius: 17px;
        min-height: 34px;
        padding: 0px 14px;
        font-size: 12px;
        outline: 0;
    }}
    QLineEdit[class="M3Input"]:focus {{
        border: 2px solid {p['primary']};
        background-color: {p['card']};
    }}
    QComboBox[class="M3Input"] {{
        background-color: {p['surface_container_high']};
        color: {p['on_surface']};
        border: 0px solid transparent;
        border-radius: 17px;
        min-height: 34px;
        padding: 0px 28px 0px 14px;
        font-size: 12px;
        font-weight: 600;
        outline: 0;
    }}
    QComboBox[class="M3Input"]:hover {{
        background-color: {p['primary_container']};
        color: {p['on_primary_container']};
    }}
    QComboBox[class="M3Input"]::drop-down {{
        border: none;
        width: 24px;
    }}
    QComboBox QAbstractItemView {{
        background-color: {p['surface_container']};
        color: {p['on_surface']};
        border: none;
        border-radius: 16px;
        selection-background-color: {p['primary_container']};
        selection-color: {p['on_primary_container']};
        padding: 6px;
        outline: 0;
    }}
    QTextEdit#JsonViewer {{
        background-color: {p['surface_container']};
        color: {p['on_surface']};
        border: none;
        border-radius: 18px;
        padding: 12px;
        font-family: "Cascadia Code", "Consolas", "Courier New", monospace;
        font-size: 11px;
    }}
    QSlider::groove:horizontal {{
        background: {p['surface_container_high']};
        height: 6px;
        border-radius: 3px;
    }}
    QSlider::sub-page:horizontal {{
        background: {p['primary']};
        height: 6px;
        border-radius: 3px;
    }}
    QSlider::handle:horizontal {{
        background: {p['primary']};
        border: 3px solid {p['surface_container']};
        width: 14px;
        height: 14px;
        margin: -7px 0;
        border-radius: 10px;
    }}
    QSlider::handle:horizontal:hover {{
        background: {p['primary_hover']};
        border: 3px solid {p['primary_container']};
        width: 16px;
        height: 16px;
        margin: -8px 0;
        border-radius: 11px;
    }}
    QScrollArea {{
        border: none;
        background-color: transparent;
    }}
    QScrollBar:vertical {{
        background: transparent;
        width: 11px;
        margin: 8px 2px;
        border-radius: 5px;
    }}
    QScrollBar:vertical:hover {{
        background: {p['surface_container']};
    }}
    QScrollBar::handle:vertical {{
        background: {p['outline_variant']};
        border: 2px solid transparent;
        border-radius: 4px;
        min-height: 44px;
    }}
    QScrollBar::handle:vertical:hover {{
        background: {p['primary']};
        border: 1px solid transparent;
        border-radius: 4px;
    }}
    QScrollBar::handle:vertical:pressed {{
        background: {p['primary_hover']};
    }}
    QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{
        height: 0px;
        width: 0px;
    }}
    QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{
        background: transparent;
    }}
    QScrollBar:horizontal {{
        height: 0px;
    }}
    #HomeContainer {{
        background-color: transparent;
    }}
    QFrame#HomeSpotlightCard {{
        background-color: {p['surface_container']};
        border: 1px solid {p['outline_variant']};
        border-radius: 16px;
    }}
    QFrame#HomeSpotlightCard:hover {{
        background-color: {p['surface_container_high']};
    }}
    QFrame#HomeMiniCard {{
        background-color: transparent;
        border: none;
        border-radius: 12px;
    }}
    QFrame#HomeMiniCard:hover {{
        background-color: {p['surface_container']};
    }}
    QFrame#HomeSourceCard {{
        background-color: transparent;
        border: 1px solid {p['outline_variant']};
        border-radius: 12px;
    }}
    QFrame#HomeSourceCard:hover {{
        background-color: {p['surface_container']};
        border: 1px solid {p['outline_variant']};
    }}
    QPushButton#HomeGenrePill {{
        background-color: {p['surface_container']};
        color: {p['on_surface']};
        border: 1px solid transparent;
        border-radius: 16px;
        min-height: 32px;
        padding: 0px 14px;
        font-size: 12px;
        font-weight: 600;
        text-align: center;
        outline: 0;
    }}
    QPushButton#HomeGenrePill:hover {{
        background-color: {p['surface_container_high']};
        border: 1px solid {p['outline_variant']};
    }}
    QPushButton#HomeLinkBtn {{
        background: transparent;
        border: none;
        color: {p['on_surface_variant']};
        font-size: 12px;
        font-weight: 600;
        padding: 2px 4px;
    }}
    QPushButton#HomeLinkBtn:hover {{
        color: {p['on_surface']};
    }}
    QLabel#HomeSectionLabel {{
        font-size: 15px;
        font-weight: 700;
        color: {p['on_surface']};
    }}
    QMenu#SourcesMenu {{
        background-color: {p['surface_container']};
        color: {p['on_surface']};
        border: 1px solid {p['outline_variant']};
        border-radius: 18px;
        padding: 8px;
        font-size: 13px;
        font-weight: 600;
    }}
    QMenu#SourcesMenu::item {{
        padding: 10px 18px 10px 12px;
        border-radius: 12px;
        margin: 2px 2px;
    }}
    QMenu#SourcesMenu::item:selected {{
        background-color: {p['primary_container']};
        color: {p['on_primary_container']};
    }}
    QMenu#SourcesMenu::separator {{
        height: 1px;
        background-color: {p['outline_variant']};
        margin: 6px 10px;
    }}
    QFrame#VideoInfoCard {{
        background-color: {p['surface_container']};
        border: 0px solid transparent;
        border-radius: 24px;
    }}
    QFrame#VideoDescBox {{
        background-color: {p['surface_container_high']};
        border: 0px solid transparent;
        border-radius: 16px;
    }}
    QPushButton#ChannelSubBtn {{
        background-color: {p['on_surface']};
        color: {p['surface']};
        border: 0px solid transparent;
        border-radius: 18px;
        min-height: 36px;
        padding: 0px 18px;
        font-size: 12px;
        font-weight: 700;
        outline: 0;
    }}
    QPushButton#ChannelSubBtn:hover {{
        background-color: {p['primary']};
        color: {p['on_primary']};
    }}
    QPushButton#ChannelSubBtn[subscribed="true"] {{
        background-color: {p['primary_container']};
        color: {p['on_primary_container']};
        border: 1px solid {p['primary']};
    }}
    QPushButton#ChannelSubBtn[subscribed="true"]:hover {{
        background-color: {p['primary_container']};
        color: {p['on_primary_container']};
    }}
    QMenu#QualityMenu {{
        background-color: rgba(20, 22, 28, 242);
        color: #FFFFFF;
        border: 1px solid rgba(255, 255, 255, 36);
        border-radius: 16px;
        padding: 8px;
        font-size: 12px;
        font-weight: 600;
    }}
    QMenu#QualityMenu::item {{
        padding: 9px 18px 9px 14px;
        border-radius: 10px;
        margin: 1px 2px;
        color: #FFFFFF;
    }}
    QMenu#QualityMenu::item:selected {{
        background-color: {p['primary']};
        color: {p['on_primary']};
    }}
    QMenu#QualityMenu::separator {{
        height: 1px;
        background-color: rgba(255, 255, 255, 32);
        margin: 5px 10px;
    }}
    QFrame#HomeStatCard {{
        background: transparent;
        border: none;
    }}
    QFrame#HomeCreatorTile {{
        background: transparent;
        border: none;
    }}
    QFrame#HomeSubPill {{
        background: transparent;
        border: none;
    }}
    QFrame#HomeHistoryPanel {{
        background-color: {p['surface_container']};
        border: 1px solid rgba(255, 255, 255, 14);
        border-radius: 20px;
    }}
    QFrame#HomeHistoryRow {{
        background-color: transparent;
        border: none;
        border-radius: 12px;
    }}
    QFrame#HomeHistoryRow:hover {{
        background-color: rgba(255, 255, 255, 14);
    }}
    QFrame#HomeSourceCard {{
        background-color: {p['surface_container']};
        border: 1px solid rgba(255, 255, 255, 12);
        border-radius: 14px;
    }}
    QFrame#HomeSourceCard:hover {{
        background-color: {p['surface_container_high']};
        border: 1px solid rgba(255, 255, 255, 32);
    }}
    QLabel#HomeSectionLabel {{
        font-size: 16px;
        font-weight: 700;
        color: {p['on_surface']};
        letter-spacing: -0.2px;
    }}
    QLabel#HomeGroupSubLabel {{
        font-size: 11px;
        font-weight: 700;
        color: {p['on_surface_variant']};
        letter-spacing: 0.7px;
    }}
    #PlayerLeftContainer, #PlayerInfoWrap, #CommentCard {{
        background-color: transparent;
        border: none;
    }}
    """


# =============================================================================
#  SCROLL SUAVE Y ANIMACIONES MODERNAS DE CARGA (MATERIAL YOU)
# =============================================================================

class SmoothScrollArea(QScrollArea):
    """QScrollArea con desplazamiento cinético suave a 60 FPS para rueda de ratón y precisión 1:1 en touchpad."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._scroll_anim: QPropertyAnimation | None = None
        self._target_val = 0
        self.verticalScrollBar().sliderPressed.connect(self._stop_anim)

    def _stop_anim(self):
        if self._scroll_anim is not None:
            self._scroll_anim.stop()

    def wheelEvent(self, event):
        vbar = self.verticalScrollBar()
        if vbar is None or vbar.maximum() <= 0 or (event.modifiers() & Qt.KeyboardModifier.ControlModifier):
            super().wheelEvent(event)
            return

        pixel_delta = event.pixelDelta()
        if not pixel_delta.isNull() and pixel_delta.y() != 0:
            self._stop_anim()
            vbar.setValue(max(vbar.minimum(), min(vbar.maximum(), vbar.value() - pixel_delta.y())))
            event.accept()
            return

        angle_y = event.angleDelta().y()
        if angle_y == 0:
            super().wheelEvent(event)
            return

        step_px = -(angle_y / 120.0) * 145.0
        cur_val = vbar.value()
        if self._scroll_anim is not None and self._scroll_anim.state() == QPropertyAnimation.State.Running:
            base_target = self._target_val
        else:
            base_target = cur_val

        new_target = int(round(max(vbar.minimum(), min(vbar.maximum(), base_target + step_px))))
        self._target_val = new_target
        if new_target == cur_val:
            event.accept()
            return

        if self._scroll_anim is None:
            self._scroll_anim = QPropertyAnimation(vbar, b"value", self)
            self._scroll_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        else:
            self._scroll_anim.stop()

        self._scroll_anim.setDuration(260)
        self._scroll_anim.setStartValue(cur_val)
        self._scroll_anim.setEndValue(new_target)
        self._scroll_anim.start()
        event.accept()


class ModernVideoLoadingStage(QFrame):
    """Escenario animado Material You durante la resolución del stream y el buffering de video."""
    back_clicked = pyqtSignal()

    def __init__(self, palette: dict, parent=None):
        super().__init__(parent)
        self._palette = palette
        self._title = "Preparando video"
        self._subtitle = ""
        self._phase_text = "Resolviendo stream..."
        self._buffer_pct = -1
        self._thumb: QPixmap | None = None
        self._angle = 0.0
        self._tick = 0
        self._shimmer_pos = -0.35

        self.setMinimumHeight(340)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

        self.back_btn = QToolButton(self)
        self.back_btn.setToolTip("Volver")
        self.back_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.back_btn.setFixedSize(40, 40)
        self.back_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.back_btn.clicked.connect(self.back_clicked.emit)
        self.back_btn.move(14, 14)

        self._timer = QTimer(self)
        self._timer.setInterval(50 if LOW_END_PC else 33)
        self._timer.timeout.connect(self._on_anim_tick)
        self.update_theme(palette)

    def update_theme(self, palette: dict):
        self._palette = palette
        self.back_btn.setIcon(make_icon("arrow_back", "#FFFFFF", 19))
        self.back_btn.setStyleSheet(
            "QToolButton { background-color: rgba(18, 20, 26, 178); "
            "border: 1px solid rgba(255, 255, 255, 42); border-radius: 20px; }"
            "QToolButton:hover { background-color: rgba(34, 38, 48, 224); "
            "border: 1px solid rgba(255, 255, 255, 86); }"
            "QToolButton:pressed { background-color: rgba(52, 58, 72, 236); }"
        )
        self.back_btn.raise_()
        self.update()

    def start_loading(self, title: str, subtitle: str = "", phase_text: str = "Resolviendo stream...", thumb: QPixmap | None = None):
        self._title = (title or "Cargando video").strip()
        self._subtitle = (subtitle or "").strip()
        self._phase_text = (phase_text or "Cargando...").strip()
        self._buffer_pct = -1
        self._thumb = thumb
        self._shimmer_pos = -0.35
        if not self._timer.isActive():
            self._timer.start()
        self.update()

    def set_phase(self, phase_text: str, buffer_pct: int = -1):
        if phase_text:
            self._phase_text = phase_text.strip()
        self._buffer_pct = max(-1, min(100, int(buffer_pct)))
        self.update()

    def set_thumbnail(self, pm: QPixmap | None):
        if pm is not None and not pm.isNull():
            self._thumb = pm
            self.update()

    def stop_loading(self):
        if self._timer.isActive():
            self._timer.stop()
        self._thumb = None

    def hideEvent(self, event):
        self.stop_loading()
        super().hideEvent(event)

    def _on_anim_tick(self):
        self._tick += 1
        self._angle = (self._angle + 5.2) % 360.0
        self._shimmer_pos += 0.022
        if self._shimmer_pos > 1.35:
            self._shimmer_pos = -0.35
        self.update()

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

        rect = QRectF(self.rect())
        w, h = rect.width(), rect.height()
        if w < 10 or h < 10:
            painter.end()
            return

        clip = QPainterPath()
        clip.addRoundedRect(rect, 24.0, 24.0)
        painter.setClipPath(clip)

        bg_grad = QLinearGradient(0.0, 0.0, w, h)
        bg_grad.setColorAt(0.0, QColor(self._palette["surface_container"]))
        bg_grad.setColorAt(1.0, QColor(self._palette["surface_container_high"]))
        painter.fillRect(rect, bg_grad)

        if self._thumb is not None and not self._thumb.isNull():
            pw, ph = float(self._thumb.width()), float(self._thumb.height())
            scale = max(w / max(1.0, pw), h / max(1.0, ph))
            dw, dh = pw * scale, ph * scale
            dx, dy = (w - dw) * 0.5, (h - dh) * 0.5
            painter.save()
            painter.setOpacity(0.18)
            painter.drawPixmap(QRectF(dx, dy, dw, dh), self._thumb, QRectF(0.0, 0.0, pw, ph))
            painter.restore()

            scrim = QColor(self._palette["surface"])
            scrim.setAlpha(155)
            painter.fillRect(rect, scrim)

        cx = w * 0.5
        cy = h * 0.41
        primary = QColor(self._palette["primary"])
        glow_c = QColor(primary)
        glow_c.setAlpha(46)
        halo = QRadialGradient(cx, cy, 130.0)
        halo.setColorAt(0.0, glow_c)
        halo.setColorAt(1.0, QColor(0, 0, 0, 0))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(halo)
        painter.drawEllipse(QRectF(cx - 130.0, cy - 130.0, 260.0, 260.0))

        # Ondas concéntricas expansivas
        for i in range(2):
            phase = ((self._tick * 0.014) + i * 0.5) % 1.0
            radius = 34.0 + phase * 48.0
            ring_c = QColor(primary)
            ring_c.setAlpha(int((1.0 - phase) * 95))
            painter.setPen(QPen(ring_c, 2.0))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawEllipse(QRectF(cx - radius, cy - radius, radius * 2.0, radius * 2.0))

        # Pista circular
        ring_r = 34.0
        ring_rect = QRectF(cx - ring_r, cy - ring_r, ring_r * 2.0, ring_r * 2.0)
        track_c = QColor(self._palette["outline_variant"])
        track_c.setAlpha(110)
        painter.setPen(QPen(track_c, 5.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        painter.drawEllipse(ring_rect)

        # Arco giratorio estilo Material 3
        if self._buffer_pct >= 0:
            span = max(24.0, (self._buffer_pct / 100.0) * 360.0)
            start_deg = 90.0 - self._angle * 0.45
        else:
            wave = 0.5 + 0.5 * math.sin(self._tick * 0.065)
            span = 45.0 + wave * 195.0
            start_deg = -(self._angle * 1.15)

        arc_pen = QPen(primary, 5.2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
        painter.setPen(arc_pen)
        painter.drawArc(ring_rect, int(start_deg * 16), int(-span * 16))

        # Texto central (% o icono play suave)
        if self._buffer_pct >= 0:
            pct_font = QFont(painter.font())
            pct_font.setPointSize(10)
            pct_font.setBold(True)
            painter.setFont(pct_font)
            painter.setPen(QColor(self._palette["on_surface"]))
            painter.drawText(ring_rect, Qt.AlignmentFlag.AlignCenter, f"{self._buffer_pct}%")
        else:
            tri = QPainterPath()
            tri.moveTo(cx - 5.0, cy - 8.0)
            tri.lineTo(cx + 9.0, cy)
            tri.lineTo(cx - 5.0, cy + 8.0)
            tri.closeSubpath()
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(primary)
            painter.drawPath(tri)

        # Píldora de estado
        pill_font = QFont(painter.font())
        pill_font.setPointSize(9)
        pill_font.setBold(True)
        painter.setFont(pill_font)
        fm_p = QFontMetrics(pill_font)
        pill_txt = self._phase_text
        pw_txt = fm_p.horizontalAdvance(pill_txt) + 28.0
        ph_txt = 26.0
        pill_rect = QRectF(cx - pw_txt * 0.5, cy + 56.0, pw_txt, ph_txt)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(self._palette["primary_container"]))
        painter.drawRoundedRect(pill_rect, 13.0, 13.0)
        painter.setPen(QColor(self._palette["on_primary_container"]))
        painter.drawText(pill_rect, Qt.AlignmentFlag.AlignCenter, pill_txt)

        # Título y subtítulo
        title_font = QFont(painter.font())
        title_font.setPointSize(11)
        title_font.setBold(True)
        painter.setFont(title_font)
        max_tw = max(180, int(w - 80))
        elided_title = QFontMetrics(title_font).elidedText(self._title, Qt.TextElideMode.ElideRight, max_tw)
        painter.setPen(QColor(self._palette["on_surface"]))
        painter.drawText(QRectF(40.0, cy + 92.0, w - 80.0, 24.0), Qt.AlignmentFlag.AlignCenter, elided_title)

        if self._subtitle:
            sub_font = QFont(painter.font())
            sub_font.setPointSize(9)
            sub_font.setBold(False)
            painter.setFont(sub_font)
            elided_sub = QFontMetrics(sub_font).elidedText(self._subtitle, Qt.TextElideMode.ElideRight, max_tw)
            painter.setPen(QColor(self._palette["on_surface_variant"]))
            painter.drawText(QRectF(40.0, cy + 116.0, w - 80.0, 20.0), Qt.AlignmentFlag.AlignCenter, elided_sub)

        # Barra shimmer moderna inferior
        bar_w = min(260.0, w * 0.45)
        bar_h = 5.0
        bar_x = cx - bar_w * 0.5
        bar_y = cy + 146.0
        bar_rect = QRectF(bar_x, bar_y, bar_w, bar_h)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(track_c)
        painter.drawRoundedRect(bar_rect, 2.5, 2.5)

        if self._buffer_pct >= 0:
            fill_w = max(8.0, bar_w * (self._buffer_pct / 100.0))
            painter.setBrush(primary)
            painter.drawRoundedRect(QRectF(bar_x, bar_y, fill_w, bar_h), 2.5, 2.5)
        else:
            clip_bar = QPainterPath()
            clip_bar.addRoundedRect(bar_rect, 2.5, 2.5)
            painter.save()
            painter.setClipPath(clip_bar)
            shim_w = bar_w * 0.42
            sx = bar_x + self._shimmer_pos * bar_w
            grad = QLinearGradient(sx, bar_y, sx + shim_w, bar_y)
            c0 = QColor(primary)
            c0.setAlpha(0)
            c1 = QColor(primary)
            c1.setAlpha(230)
            grad.setColorAt(0.0, c0)
            grad.setColorAt(0.5, c1)
            grad.setColorAt(1.0, c0)
            painter.fillRect(QRectF(sx, bar_y, shim_w, bar_h), grad)
            painter.restore()

        painter.end()


class SkeletonCard(QFrame):
    """Tarjeta esqueleto con brillo shimmer animado mientras llegan resultados JSON."""

    def __init__(self, palette: dict, thumb_height: int = 152, parent=None):
        super().__init__(parent)
        self._palette = palette
        self._thumb_h = max(96, int(thumb_height))
        self._phase = -0.35
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setMinimumWidth(160)
        self.setFixedHeight(self._thumb_h + 132)

        self._timer = QTimer(self)
        self._timer.setInterval(150 if LOW_END_PC else 110)
        self._timer.timeout.connect(self._step)
        self.destroyed.connect(self._timer.stop)
        self._timer.start()

    def stop_anim(self):
        if self._timer.isActive():
            self._timer.stop()

    def _step(self):
        self._phase += 0.06
        if self._phase > 1.35:
            self._phase = -0.35
        if self.isVisible():
            self.update()

    def hideEvent(self, event):
        self.stop_anim()
        super().hideEvent(event)

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = QRectF(self.rect())
        w = rect.width()

        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(self._palette["surface_container"]))
        painter.drawRoundedRect(rect, 24.0, 24.0)

        base_c = QColor(self._palette["surface_container_high"])
        hi_c = QColor(self._palette["outline_variant"])
        hi_c.setAlpha(135)

        grad = QLinearGradient((self._phase - 0.25) * w, 0.0, (self._phase + 0.25) * w, 0.0)
        grad.setColorAt(0.0, base_c)
        grad.setColorAt(0.5, hi_c)
        grad.setColorAt(1.0, base_c)
        painter.setBrush(grad)

        painter.drawRoundedRect(QRectF(14.0, 14.0, w - 28.0, float(self._thumb_h)), 16.0, 16.0)
        y = 14.0 + self._thumb_h + 12.0
        painter.drawRoundedRect(QRectF(14.0, y, 74.0, 16.0), 8.0, 8.0)
        y += 26.0
        painter.drawRoundedRect(QRectF(14.0, y, w - 28.0, 14.0), 7.0, 7.0)
        y += 20.0
        painter.drawRoundedRect(QRectF(14.0, y, (w - 28.0) * 0.68, 12.0), 6.0, 6.0)
        y += 22.0
        painter.drawRoundedRect(QRectF(14.0, y, w - 106.0, 32.0), 16.0, 16.0)
        painter.end()


# =============================================================================
#  WIDGETS DINÁMICOS DE LA PÁGINA PRINCIPAL (INICIO ÚNICO EN CADA SESIÓN)
# =============================================================================

_SPANISH_WEEKDAYS = ("Lunes", "Martes", "Miércoles", "Jueves", "Viernes", "Sábado", "Domingo")
_SPANISH_MONTHS = (
    "enero", "febrero", "marzo", "abril", "mayo", "junio",
    "julio", "agosto", "septiembre", "octubre", "noviembre", "diciembre",
)

HOME_GENRES = [
    {"title": "Lo-Fi", "query": "lofi hip hop beats study", "kind": "music"},
    {"title": "Rock clásico", "query": "classic rock greatest hits", "kind": "music"},
    {"title": "Jazz", "query": "cozy coffee shop jazz music", "kind": "music"},
    {"title": "Indie latino", "query": "indie rock pop en español", "kind": "music"},
    {"title": "Electrónica", "query": "chill deep house melodic mix", "kind": "music"},
    {"title": "Piano", "query": "modern neoclassical piano", "kind": "music"},
    {"title": "Bandas sonoras", "query": "epic movie soundtrack orchestra", "kind": "music"},
    {"title": "Hip-Hop", "query": "chill boom bap hip hop instrumental", "kind": "music"},
    {"title": "Anime", "query": "anime openings best collection", "kind": "video"},
    {"title": "Podcasts", "query": "podcast tecnologia español", "kind": "video"},
    {"title": "Documentales", "query": "documental ciencia espacio español", "kind": "video"},
    {"title": "Acústico", "query": "acoustic live session unplugged", "kind": "video"},
]


def _spanish_date_text(now: datetime.datetime | None = None) -> str:
    dt = now or datetime.datetime.now()
    weekday = _SPANISH_WEEKDAYS[dt.weekday()]
    month = _SPANISH_MONTHS[dt.month - 1]
    return f"{weekday}, {dt.day} de {month}"


def _greeting_for_hour(hour: int) -> str:
    if 5 <= hour < 12:
        return "Buenos días"
    if 12 <= hour < 19:
        return "Buenas tardes"
    return "Buenas noches"


_HOME_PROFILES_CACHE_FILE = _NIKI_CONFIG_DIR / "home_profiles_cache.json"
_HOME_PROFILE_TTL_SEC = 86400


def _load_home_profiles_cache() -> dict[str, dict]:
    if _HOME_PROFILES_CACHE_FILE.is_file():
        try:
            raw = json.loads(_HOME_PROFILES_CACHE_FILE.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return raw
        except Exception:
            pass
    return {}


def _save_home_profiles_cache(cache: dict[str, dict]):
    try:
        _NIKI_CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        _HOME_PROFILES_CACHE_FILE.write_text(
            json.dumps(cache, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except Exception:
        pass


def _extract_dominant_color(pm: QPixmap | None, fallback: str = "#0B57D0") -> QColor:
    if pm is None or pm.isNull():
        return QColor(fallback)
    tiny = pm.scaled(1, 1, Qt.AspectRatioMode.IgnoreAspectRatio, Qt.TransformationMode.SmoothTransformation)
    img = tiny.toImage()
    if img.isNull():
        return QColor(fallback)
    c = img.pixelColor(0, 0)
    h, s, v, _ = c.getHsvF()
    if h < 0:
        return QColor(fallback)
    s = max(0.32, min(0.76, s))
    v = max(0.34, min(0.80, v))
    out = QColor()
    out.setHsvF(h, s, v, 1.0)
    return out


def _format_listen_duration(total_seconds: int) -> str:
    sec = max(0, int(total_seconds or 0))
    if sec < 60:
        return f"{sec} s" if sec > 0 else "0 min"
    mins = sec // 60
    if mins < 60:
        return f"{mins} min"
    hours, rem_m = divmod(mins, 60)
    return f"{hours} h {rem_m} min" if rem_m > 0 else f"{hours} h"


def _compute_home_analytics(history: list[dict], favorites: list[dict], profiles_cache: dict[str, dict]) -> tuple[list[dict], dict]:
    artist_map: dict[str, dict] = {}
    platform_counts: dict[str, dict] = {}
    total_duration_sec = 0
    ignore_names = {"", "desconocido", "local", "música local", "video local", "canal", "youtube"}

    def _touch_artist(it: dict) -> dict | None:
        raw_name = str(it.get("artist") or "").strip()
        key = raw_name.lower()
        if key in ignore_names:
            return None
        entry = artist_map.get(key)
        if entry is None:
            cached = profiles_cache.get(key) or {}
            entry = {
                "key": key,
                "name": str(cached.get("name") or raw_name),
                "plays": 0,
                "favs": 0,
                "duration_sec": 0,
                "channel_url": str(it.get("channel_url") or cached.get("channel_url") or "").strip(),
                "avatar": str(cached.get("avatar") or it.get("channel_avatar") or "").strip(),
                "subscribers_text": str(cached.get("subscribers_text") or it.get("channel_subscribers_text") or "").strip(),
                "fallback_thumb": str(it.get("thumbnail") or "").strip(),
                "sample_url": str(it.get("url") or "").strip(),
                "platform": str(it.get("platform") or "").strip(),
                "platform_name": str(it.get("platform_name") or "").strip(),
                "platform_color": str(it.get("platform_color") or "").strip(),
                "items": [],
            }
            artist_map[key] = entry
        else:
            if not entry["channel_url"] and it.get("channel_url"):
                entry["channel_url"] = str(it.get("channel_url")).strip()
            if not entry["avatar"] and it.get("channel_avatar"):
                entry["avatar"] = str(it.get("channel_avatar")).strip()
            if not entry["fallback_thumb"] and it.get("thumbnail"):
                entry["fallback_thumb"] = str(it.get("thumbnail")).strip()
            if not entry["sample_url"] and "youtu" in str(it.get("url") or "").lower():
                entry["sample_url"] = str(it.get("url")).strip()
        return entry

    for it in history:
        if not isinstance(it, dict):
            continue
        dur = 0
        try:
            dur = max(0, int(it.get("duration") or 0))
        except (TypeError, ValueError):
            dur = 0
        total_duration_sec += dur

        pname = str(it.get("platform_name") or it.get("platform") or "Otro").strip()
        pcolor = str(it.get("platform_color") or "#0B57D0").strip()
        pkey = pname.lower()
        p_ent = platform_counts.get(pkey)
        if p_ent is None:
            p_ent = {"name": pname, "color": pcolor, "count": 0}
            platform_counts[pkey] = p_ent
        p_ent["count"] += 1

        a_ent = _touch_artist(it)
        if a_ent is not None:
            a_ent["plays"] += 1
            a_ent["duration_sec"] += dur
            a_ent["items"].append(it)

    for it in favorites:
        if not isinstance(it, dict):
            continue
        a_ent = _touch_artist(it)
        if a_ent is not None:
            a_ent["favs"] += 1
            if it not in a_ent["items"]:
                a_ent["items"].append(it)

    ranked_artists = sorted(
        artist_map.values(),
        key=lambda x: (x["plays"], x["favs"], x["duration_sec"]),
        reverse=True,
    )

    total_plays = len(history)
    top_platform = max(platform_counts.values(), key=lambda x: x["count"]) if platform_counts else None
    top_platform_pct = int(round((top_platform["count"] * 100.0) / max(1, total_plays))) if top_platform else 0

    stats = {
        "total_plays": total_plays,
        "total_duration_sec": total_duration_sec,
        "total_duration_text": _format_listen_duration(total_duration_sec),
        "total_favorites": len(favorites),
        "unique_artists": len(ranked_artists),
        "top_platform_name": top_platform["name"] if top_platform else "—",
        "top_platform_color": top_platform["color"] if top_platform else "",
        "top_platform_pct": top_platform_pct,
    }
    return ranked_artists, stats


class HomeArtistProfilesThread(QThread):
    """Descarga en segundo plano el perfil y avatar real de los artistas/canales más vistos."""
    profile_ready = pyqtSignal(str, dict)

    def __init__(self, targets: list[dict], existing_cache: dict[str, dict], force_refresh: bool = False, parent=None):
        super().__init__(parent)
        self.targets = [dict(t) for t in targets[:6]]
        self.existing_cache = {k: dict(v) for k, v in existing_cache.items()}
        self.force_refresh = bool(force_refresh)

    def run(self):
        now_ts = time.time()
        for entry in self.targets:
            if self.isInterruptionRequested():
                return
            key = str(entry.get("key") or "").strip().lower()
            if not key:
                continue
            cached = self.existing_cache.get(key) or {}
            cached_age = now_ts - float(cached.get("updated_at") or 0.0)
            if not self.force_refresh and cached.get("avatar") and cached_age < _HOME_PROFILE_TTL_SEC:
                continue

            ch_url = str(entry.get("channel_url") or cached.get("channel_url") or "").strip()
            sample_url = str(entry.get("sample_url") or "").strip()
            if not ch_url and "youtu" in sample_url.lower():
                ch_url = get_channel_url_from_video(sample_url, timeout=6)
            if self.isInterruptionRequested():
                return
            if not ch_url:
                continue

            prof: dict = {}
            if "youtube.com" in ch_url.lower():
                try:
                    raw = get_channel_profile(ch_url, force_refresh=self.force_refresh)
                    if isinstance(raw, dict):
                        prof = raw
                except Exception:
                    prof = {}
            if self.isInterruptionRequested():
                return

            payload = {
                "name": str(prof.get("name") or entry.get("name") or "").strip(),
                "channel_url": ch_url,
                "avatar": str(prof.get("avatar") or cached.get("avatar") or "").strip(),
                "subscribers_text": str(prof.get("subscribers_text") or cached.get("subscribers_text") or "").strip(),
                "updated_at": now_ts,
            }
            if payload["avatar"] or payload["channel_url"]:
                self.profile_ready.emit(key, payload)


class HomeRingAvatarWidget(QWidget):
    """Avatar circular con aro degradado ambiental y recorte cutout opcional para superponerse en banners."""

    def __init__(self, size: int = 76, ring_width: float = 3.0, cutout_width: float = 0.0, parent=None):
        super().__init__(parent)
        self._size = int(size)
        self._ring_width = float(ring_width)
        self._cutout_width = float(cutout_width)
        self._cutout_color: QColor | None = None
        self._pixmap: QPixmap | None = None
        self._letter = "N"
        self._accent = QColor("#A8C7FA")
        self._bg = QColor("#1D212B")
        self.setFixedSize(self._size, self._size)

    def set_avatar_size(self, size: int):
        sz = max(32, int(size))
        if sz != self._size:
            self._size = sz
            self.setFixedSize(sz, sz)
            self.update()

    def set_cutout_color(self, color: QColor | str | None, width: float | None = None):
        if color is None:
            self._cutout_color = None
        else:
            self._cutout_color = QColor(color) if isinstance(color, str) else QColor(color)
        if width is not None:
            self._cutout_width = float(width)
        self.update()

    def set_accent(self, color: QColor | str):
        self._accent = QColor(color) if isinstance(color, str) else QColor(color)
        self.update()

    def set_bg(self, color: QColor | str):
        self._bg = QColor(color) if isinstance(color, str) else QColor(color)
        self.update()

    def set_avatar(self, pm: QPixmap | None, letter: str = "N"):
        self._letter = (letter or "?").strip()[:1].upper() or "?"
        self._pixmap = pm if (pm is not None and not pm.isNull()) else None
        self.update()

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

        w = float(self.width())
        h = float(self.height())
        cw = self._cutout_width if (self._cutout_color is not None and self._cutout_width > 0) else 0.0
        if cw > 0:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(self._cutout_color)
            painter.drawEllipse(QRectF(0.0, 0.0, w, h))

        rw = self._ring_width
        ring_inset = cw + 1.0 if cw > 0 else 0.5
        if rw > 0:
            grad = QLinearGradient(0.0, 0.0, w, h)
            c1 = QColor(self._accent)
            c2 = c1.lighter(135)
            grad.setColorAt(0.0, c1)
            grad.setColorAt(1.0, c2)
            painter.setPen(QPen(grad, rw))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            pad = ring_inset + rw * 0.5
            painter.drawEllipse(QRectF(pad, pad, w - pad * 2.0, h - pad * 2.0))

        inset = ring_inset + (rw + 2.5 if rw > 0 else 0.0)
        inner = QRectF(inset, inset, max(4.0, w - inset * 2.0), max(4.0, h - inset * 2.0))
        clip = QPainterPath()
        clip.addEllipse(inner)
        painter.setClipPath(clip)

        if self._pixmap is not None and not self._pixmap.isNull():
            pw, ph = float(self._pixmap.width()), float(self._pixmap.height())
            scale = max(inner.width() / max(1.0, pw), inner.height() / max(1.0, ph))
            dw, dh = pw * scale, ph * scale
            dx = inner.x() + (inner.width() - dw) * 0.5
            dy = inner.y() + (inner.height() - dh) * 0.5
            painter.drawPixmap(QRectF(dx, dy, dw, dh), self._pixmap, QRectF(0.0, 0.0, pw, ph))
        else:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(self._accent)
            painter.drawEllipse(inner)
            font = QFont(painter.font())
            font.setPointSize(max(11, int(inner.width() * 0.38)))
            font.setBold(True)
            painter.setFont(font)
            painter.setPen(QColor("#FFFFFF"))
            painter.drawText(inner, Qt.AlignmentFlag.AlignCenter, self._letter)

        painter.end()


def _is_dark_palette(p: dict) -> bool:
    return QColor(str(p.get("surface") or "#0F1116")).lightness() < 128


def _paint_ambient_cover(
    painter: QPainter,
    rect: QRectF,
    pm: QPixmap | None,
    radius: float = 14.0,
    fallback_bg: QColor | None = None,
):
    clip = QPainterPath()
    clip.addRoundedRect(rect, radius, radius)
    painter.save()
    painter.setClipPath(clip)
    painter.fillRect(rect, fallback_bg or QColor("#181C24"))
    if pm is not None and not pm.isNull():
        pw, ph = float(pm.width()), float(pm.height())
        src_ratio = pw / max(1.0, ph)
        dst_ratio = rect.width() / max(1.0, rect.height())
        if abs(src_ratio - dst_ratio) / max(0.01, dst_ratio) <= 0.16:
            scale = max(rect.width() / max(1.0, pw), rect.height() / max(1.0, ph))
            dw, dh = pw * scale, ph * scale
            dx = rect.x() + (rect.width() - dw) * 0.5
            dy = rect.y() + (rect.height() - dh) * 0.5
            painter.drawPixmap(QRectF(dx, dy, dw, dh), pm, QRectF(0.0, 0.0, pw, ph))
        else:
            tiny = pm.scaled(22, 22, Qt.AspectRatioMode.IgnoreAspectRatio, Qt.TransformationMode.SmoothTransformation)
            blur_bg = tiny.scaled(
                max(1, int(rect.width())),
                max(1, int(rect.height())),
                Qt.AspectRatioMode.IgnoreAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            painter.drawPixmap(rect, blur_bg, QRectF(0.0, 0.0, float(blur_bg.width()), float(blur_bg.height())))
            painter.fillRect(rect, QColor(8, 10, 14, 128))
            scale = min(rect.width() / max(1.0, pw), rect.height() / max(1.0, ph))
            dw, dh = pw * scale, ph * scale
            dx = rect.x() + (rect.width() - dw) * 0.5
            dy = rect.y() + (rect.height() - dh) * 0.5
            inner_rect = QRectF(dx, dy, dw, dh)
            inner_clip = QPainterPath()
            inner_clip.addRoundedRect(inner_rect, min(10.0, radius * 0.72), min(10.0, radius * 0.72))
            painter.save()
            painter.setClipPath(inner_clip)
            painter.drawPixmap(inner_rect, pm, QRectF(0.0, 0.0, pw, ph))
            painter.restore()
    painter.restore()


_HOME_GENRE_STYLES: dict[str, tuple[str, str, str]] = {
    "Lo-Fi": ("#7C6CF6", "#312E81", "headphones"),
    "Rock clásico": ("#EF4444", "#7F1D1D", "music_note"),
    "Jazz": ("#F59E0B", "#78350F", "graphic_eq"),
    "Indie latino": ("#EC4899", "#831843", "sparkle"),
    "Electrónica": ("#06B6D4", "#155E75", "disc"),
    "Piano": ("#94A3B8", "#334155", "music_note"),
    "Bandas sonoras": ("#A78BFA", "#4C1D95", "movie"),
    "Hip-Hop": ("#FB923C", "#7C2D12", "graphic_eq"),
    "Anime": ("#FB7185", "#881337", "sparkle"),
    "Podcasts": ("#C084FC", "#581C87", "headphones"),
    "Documentales": ("#34D399", "#065F46", "globe"),
    "Acústico": ("#FBBF24", "#713F12", "music_note"),
}


def _compute_artist_badge(plays: int, favs: int = 0, duration_sec: int = 0, share_pct: int = 0) -> dict:
    p = max(0, int(plays or 0))
    f = max(0, int(favs or 0))
    mins = max(0, int(duration_sec or 0)) // 60
    sh = max(0, int(share_pct or 0))

    if p >= 40 or mins >= 180 or (p >= 20 and sh >= 35):
        return {
            "tier": "legend",
            "label": "Leyenda",
            "tag": "TOP 1% · LEYENDA",
            "short": "LEYENDA",
            "c1": "#FF85C0",
            "c2": "#A855F7",
            "progress_pct": 100,
            "next_hint": "Insignia máxima desbloqueada",
            "icon": "sparkle",
        }
    if p >= 18 or mins >= 75:
        pct = min(99, max(8, int(round((p / 40.0) * 100))))
        return {
            "tier": "superfan",
            "label": "Súper Fan",
            "tag": "SÚPER FAN",
            "short": "SÚPER",
            "c1": "#FDE68A",
            "c2": "#D97706",
            "progress_pct": pct,
            "next_hint": f"{p}/40 repr. para Leyenda",
            "icon": "heart",
        }
    if p >= 8 or mins >= 30:
        pct = min(99, max(8, int(round((p / 18.0) * 100))))
        return {
            "tier": "vip",
            "label": "Oyente VIP",
            "tag": "OYENTE VIP",
            "short": "VIP",
            "c1": "#E2E8F0",
            "c2": "#64748B",
            "progress_pct": pct,
            "next_hint": f"{p}/18 repr. para Súper Fan",
            "icon": "headphones",
        }
    if p >= 4 or f >= 2:
        pct = min(99, max(8, int(round((p / 8.0) * 100))))
        return {
            "tier": "rising",
            "label": "En ascenso",
            "tag": "EN ASCENSO",
            "short": "FAN",
            "c1": "#FDBA74",
            "c2": "#C2410C",
            "progress_pct": pct,
            "next_hint": f"{p}/8 repr. para Oyente VIP",
            "icon": "music_note",
        }
    pct = min(99, max(12, int(round((p / 4.0) * 100)))) if p > 0 else 0
    return {
        "tier": "new",
        "label": "Nuevo",
        "tag": "DESCUBIERTO",
        "short": "NUEVO",
        "c1": "#94A3B8",
        "c2": "#334155",
        "progress_pct": pct,
        "next_hint": f"{p}/4 repr. para En ascenso",
        "icon": "disc",
    }


def _compute_listener_milestones(insights: dict, dl_total: int, subs_count: int) -> list[dict]:
    streak_d = max(0, int(insights.get("streak_days") or 0))
    total_hours = max(0.0, float(insights.get("total_duration_sec") or 0) / 3600.0)
    unique_a = max(0, int(insights.get("unique_artists") or 0))
    fav_n = max(0, int(insights.get("total_favorites") or 0))
    dl_n = max(0, int(dl_total or 0))
    sub_n = max(0, int(subs_count or 0))

    hour_target = 50.0 if total_hours >= 24.0 else 24.0
    artist_target = 50 if unique_a >= 25 else 25
    fav_target = 25 if fav_n >= 10 else 10
    dl_target = 50 if dl_n >= 25 else 25
    streak_target = 14 if streak_d >= 7 else 7
    sub_target = 10 if sub_n >= 5 else 5

    specs = [
        ("Racha activa", f"{streak_d} / {streak_target} d", min(100, int(round((streak_d / streak_target) * 100))), streak_d >= 7, "#FB7185", "#BE123C", "sparkle"),
        ("Melómano", f"{total_hours:.1f} / {int(hour_target)} h", min(100, int(round((total_hours / hour_target) * 100))), total_hours >= 24.0, "#FBBF24", "#B45309", "headphones"),
        ("Explorador", f"{unique_a} / {artist_target}", min(100, int(round((unique_a / artist_target) * 100))), unique_a >= 25, "#38BDF8", "#0369A1", "globe"),
        ("Coleccionista", f"{fav_n} / {fav_target}", min(100, int(round((fav_n / fav_target) * 100))), fav_n >= 10, "#F472B6", "#9D174D", "heart"),
        ("Sin conexión", f"{dl_n} / {dl_target}", min(100, int(round((dl_n / dl_target) * 100))), dl_n >= 25, "#34D399", "#047857", "download"),
        ("Comunidad", f"{sub_n} / {sub_target}", min(100, int(round((sub_n / sub_target) * 100))), sub_n >= 5, "#C084FC", "#6D28D9", "play_circle"),
    ]
    return [
        {
            "title": t,
            "value_text": v,
            "pct": pct,
            "unlocked": bool(unl),
            "c1": c1,
            "c2": c2,
            "icon": ic,
        }
        for t, v, pct, unl, c1, c2, ic in specs
    ]


def _compute_home_dna(history: list[dict], fallback_color: str = "#FF6EB4") -> dict:
    plat_map: dict[str, dict] = {}
    day_counts = {"Mañana": 0, "Tarde": 0, "Noche": 0}
    music_n = 0
    video_n = 0

    for it in history:
        if not isinstance(it, dict):
            continue
        pname = str(it.get("platform_name") or it.get("platform") or "Otro").strip()
        pcolor = str(it.get("platform_color") or fallback_color).strip() or fallback_color
        pkey = pname.lower()
        ent = plat_map.get(pkey)
        if ent is None:
            ent = {"name": pname, "color": pcolor, "count": 0}
            plat_map[pkey] = ent
        ent["count"] += 1

        if str(it.get("kind") or "").lower() == "music":
            music_n += 1
        else:
            video_n += 1

        raw_ts = str(it.get("played_at") or "").strip()
        if raw_ts:
            try:
                hr = datetime.datetime.fromisoformat(raw_ts).hour
                if 5 <= hr < 12:
                    day_counts["Mañana"] += 1
                elif 12 <= hr < 19:
                    day_counts["Tarde"] += 1
                else:
                    day_counts["Noche"] += 1
            except ValueError:
                pass

    total = max(1, sum(x["count"] for x in plat_map.values()))
    ordered = sorted(plat_map.values(), key=lambda x: x["count"], reverse=True)
    top_plats: list[dict] = []
    if len(ordered) <= 4:
        for p in ordered:
            top_plats.append({**p, "pct": int(round((p["count"] * 100.0) / total))})
    else:
        for p in ordered[:3]:
            top_plats.append({**p, "pct": int(round((p["count"] * 100.0) / total))})
        other_cnt = sum(p["count"] for p in ordered[3:])
        top_plats.append({
            "name": "Otras",
            "color": "#64748B",
            "count": other_cnt,
            "pct": int(round((other_cnt * 100.0) / total)),
        })

    timed_total = sum(day_counts.values())
    max_day = max(1, max(day_counts.values()))
    dayparts = [
        {"label": "Mañana", "count": day_counts["Mañana"], "pct": int(round((day_counts["Mañana"] * 100.0) / max_day)), "icon": "sun"},
        {"label": "Tarde", "count": day_counts["Tarde"], "pct": int(round((day_counts["Tarde"] * 100.0) / max_day)), "icon": "sparkle"},
        {"label": "Noche", "count": day_counts["Noche"], "pct": int(round((day_counts["Noche"] * 100.0) / max_day)), "icon": "moon"},
    ]
    top_daypart = max(day_counts.items(), key=lambda kv: kv[1])[0] if timed_total > 0 else "—"
    mv_total = max(1, music_n + video_n)
    return {
        "platforms": top_plats,
        "dayparts": dayparts,
        "top_daypart": top_daypart,
        "music_pct": int(round((music_n * 100.0) / mv_total)) if (music_n + video_n) > 0 else 0,
        "video_pct": int(round((video_n * 100.0) / mv_total)) if (music_n + video_n) > 0 else 0,
        "has_data": bool(history),
    }


def _paint_badge_crest(
    painter: QPainter,
    cx: float,
    cy: float,
    size: float,
    c1_hex: str,
    c2_hex: str,
    icon_name: str = "sparkle",
):
    r = size * 0.5
    poly = QPainterPath()
    for i in range(6):
        ang = math.radians(-90 + i * 60)
        px = cx + math.cos(ang) * r
        py = cy + math.sin(ang) * r
        if i == 0:
            poly.moveTo(px, py)
        else:
            poly.lineTo(px, py)
    poly.closeSubpath()

    grad = QLinearGradient(cx - r, cy - r, cx + r, cy + r)
    grad.setColorAt(0.0, QColor(c1_hex))
    grad.setColorAt(1.0, QColor(c2_hex))
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setPen(QPen(QColor(255, 255, 255, 110), 1.0))
    painter.setBrush(grad)
    painter.drawPath(poly)

    ic_sz = max(10, int(round(size * 0.52)))
    ic_pm = render_svg_pixmap(icon_name, "#FFFFFF", ic_sz)
    painter.drawPixmap(int(cx - ic_sz * 0.5), int(cy - ic_sz * 0.5), ic_pm)
    painter.restore()


class _SleekProgressBar(QWidget):
    """Barra pill vectorial anti-aliased (inmune a los recortes de QProgressBar en Fusion)."""

    def __init__(self, height: int = 6, parent=None):
        super().__init__(parent)
        self._value = 0
        self._c1 = QColor("#FF6EB4")
        self._c2 = QColor("#A855F7")
        self._track = QColor(255, 255, 255, 34)
        self.setFixedHeight(max(4, int(height)))
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

    def set_progress(self, pct: int, c1: str | QColor, c2: str | QColor | None = None, dark: bool = True):
        self._value = max(0, min(100, int(pct)))
        self._c1 = QColor(c1) if isinstance(c1, str) else QColor(c1)
        self._c2 = (QColor(c2) if isinstance(c2, str) else QColor(c2)) if c2 is not None else self._c1.lighter(122)
        self._track = QColor(255, 255, 255, 34) if dark else QColor(0, 0, 0, 22)
        self.update()

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        w = float(self.width())
        h = float(self.height())
        if w <= 2 or h <= 1:
            painter.end()
            return
        r = h * 0.5
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(self._track)
        painter.drawRoundedRect(QRectF(0.0, 0.0, w, h), r, r)
        if self._value > 0:
            fw = max(h, w * (self._value / 100.0))
            grad = QLinearGradient(0.0, 0.0, fw, 0.0)
            grad.setColorAt(0.0, self._c1)
            grad.setColorAt(1.0, self._c2)
            painter.setBrush(grad)
            painter.drawRoundedRect(QRectF(0.0, 0.0, min(w, fw), h), r, r)
        painter.end()


class HomeFanBadgeCard(QFrame):
    """Insignia de oyente estilo YouTube Music: emblema hexagonal metálico sobre avatar real y progreso al siguiente nivel."""
    clicked = pyqtSignal(dict)

    def __init__(self, artist: dict, badge: dict, share_pct: int, palette: dict, parent=None):
        super().__init__(parent)
        self.data = artist
        self.badge = badge
        self._share_pct = int(share_pct)
        self._palette = palette
        self._hovered = False
        self.thumb_url = str(artist.get("avatar") or artist.get("fallback_thumb") or "").strip()
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setFixedHeight(124)

        lay = QHBoxLayout(self)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.setSpacing(14)

        self.avatar_widget = HomeRingAvatarWidget(size=66, ring_width=2.8, parent=self)
        self.avatar_widget.set_accent(badge["c1"])
        self.avatar_widget.set_avatar(None, str(artist.get("name") or "A"))
        lay.addWidget(self.avatar_widget, 0, Qt.AlignmentFlag.AlignVCenter)

        col = QVBoxLayout()
        col.setSpacing(3)
        col.addStretch(1)

        tag_row = QHBoxLayout()
        tag_row.setSpacing(6)
        self.tier_lbl = QLabel(str(badge.get("tag") or "FAN"))
        tag_row.addWidget(self.tier_lbl)
        tag_row.addStretch(1)
        col.addLayout(tag_row)

        name = str(artist.get("name") or "Artista")
        self.name_lbl = QLabel(name if len(name) <= 22 else name[:19] + "…")
        self.name_lbl.setToolTip(name)
        col.addWidget(self.name_lbl)

        plays = int(artist.get("plays") or 0)
        dur_txt = _format_listen_duration(int(artist.get("duration_sec") or 0))
        meta_parts = [f"{plays} repr."]
        if int(artist.get("duration_sec") or 0) >= 60:
            meta_parts.append(dur_txt)
        if self._share_pct > 0:
            meta_parts.append(f"{self._share_pct}%")
        self.meta_lbl = QLabel("  ·  ".join(meta_parts))
        col.addWidget(self.meta_lbl)

        col.addSpacing(3)
        self.prog_bar = _SleekProgressBar(height=5, parent=self)
        col.addWidget(self.prog_bar)

        self.hint_lbl = QLabel(str(badge.get("next_hint") or ""))
        col.addWidget(self.hint_lbl)
        col.addStretch(1)
        lay.addLayout(col, 1)

        self.update_theme(palette)

    def enterEvent(self, event):
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit(self.data)
        super().mouseReleaseEvent(event)

    def set_thumbnail_pixmap(self, pm: QPixmap):
        if pm is None or pm.isNull():
            return
        self.avatar_widget.set_avatar(pm, str(self.data.get("name") or "A"))

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        path = QPainterPath()
        path.addRoundedRect(rect, 20.0, 20.0)

        dark = _is_dark_palette(self._palette)
        bg = QColor("#0B0B0E" if (dark and str(self._palette.get("surface")).lower() == "#000000") else self._palette["surface_container"])
        if self._hovered:
            bg = bg.lighter(124 if dark else 98)
        painter.fillPath(path, bg)

        c1 = QColor(self.badge["c1"])
        c2 = QColor(self.badge["c2"])
        glow = QRadialGradient(48.0, rect.height() * 0.5, rect.width() * 0.72)
        g0 = QColor(c1)
        g0.setAlpha(68 if self._hovered else (42 if dark else 26))
        g1 = QColor(c2)
        g1.setAlpha(18 if dark else 10)
        glow.setColorAt(0.0, g0)
        glow.setColorAt(0.55, g1)
        glow.setColorAt(1.0, QColor(0, 0, 0, 0))
        painter.save()
        painter.setClipPath(path)
        painter.fillRect(rect, glow)
        painter.restore()

        rim = QColor(c1)
        rim.setAlpha(155 if self._hovered else (56 if dark else 34))
        painter.setPen(QPen(rim, 1.0))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawPath(path)

        # Cresta hexagonal metálica arriba a la derecha
        _paint_badge_crest(
            painter,
            rect.width() - 26.0,
            26.0,
            26.0,
            self.badge["c1"],
            self.badge["c2"],
            str(self.badge.get("icon") or "sparkle"),
        )
        painter.end()

    def update_theme(self, palette: dict):
        self._palette = palette
        dark = _is_dark_palette(palette)
        self.avatar_widget.set_bg(palette["surface_container_high"])
        self.tier_lbl.setStyleSheet(
            f"font-size: 9px; font-weight: 800; letter-spacing: 0.9px; color: {self.badge['c1']}; background: transparent;"
        )
        self.name_lbl.setStyleSheet(
            f"font-size: 15px; font-weight: 800; color: {palette['on_surface']}; background: transparent;"
        )
        self.meta_lbl.setStyleSheet(
            f"font-size: 11px; font-weight: 500; color: {palette['on_surface_variant']}; background: transparent;"
        )
        self.hint_lbl.setStyleSheet(
            f"font-size: 10px; font-weight: 600; color: {palette['on_surface_variant']}; background: transparent;"
        )
        self.prog_bar.set_progress(
            int(self.badge.get("progress_pct") or 0),
            self.badge["c1"],
            self.badge["c2"],
            dark=dark,
        )
        self.update()


class HomeMilestonePill(QFrame):
    """Chip elegante de logro personal desbloqueable."""

    def __init__(self, spec: dict, palette: dict, parent=None):
        super().__init__(parent)
        self.spec = spec
        self._palette = palette
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setFixedHeight(66)

        lay = QHBoxLayout(self)
        lay.setContentsMargins(12, 9, 14, 9)
        lay.setSpacing(11)

        self.crest_space = QWidget(self)
        self.crest_space.setFixedSize(34, 34)
        lay.addWidget(self.crest_space, 0, Qt.AlignmentFlag.AlignVCenter)

        col = QVBoxLayout()
        col.setSpacing(2)
        col.addStretch(1)

        top = QHBoxLayout()
        top.setSpacing(6)
        self.title_lbl = QLabel(str(spec.get("title") or ""))
        top.addWidget(self.title_lbl)
        top.addStretch(1)
        self.val_lbl = QLabel(str(spec.get("value_text") or ""))
        top.addWidget(self.val_lbl)
        col.addLayout(top)

        self.bar = _SleekProgressBar(height=4, parent=self)
        col.addWidget(self.bar)
        col.addStretch(1)
        lay.addLayout(col, 1)

        self.update_theme(palette)

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        path = QPainterPath()
        path.addRoundedRect(rect, 15.0, 15.0)
        dark = _is_dark_palette(self._palette)
        unlocked = bool(self.spec.get("unlocked"))

        bg = QColor("#0B0B0F" if (dark and str(self._palette.get("surface")).lower() == "#000000") else self._palette["surface_container"])
        painter.fillPath(path, bg)
        if unlocked:
            glow = QRadialGradient(28.0, rect.height() * 0.5, rect.width() * 0.6)
            gc = QColor(self.spec["c1"])
            gc.setAlpha(48 if dark else 26)
            glow.setColorAt(0.0, gc)
            glow.setColorAt(1.0, QColor(0, 0, 0, 0))
            painter.save()
            painter.setClipPath(path)
            painter.fillRect(rect, glow)
            painter.restore()
            rim = QColor(self.spec["c1"])
            rim.setAlpha(95 if dark else 65)
        else:
            rim = QColor(255, 255, 255, 16) if dark else QColor(0, 0, 0, 14)

        painter.setPen(QPen(rim, 1.0))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawPath(path)

        c1 = self.spec["c1"] if unlocked else ("#475569" if dark else "#94A3B8")
        c2 = self.spec["c2"] if unlocked else ("#1E293B" if dark else "#64748B")
        _paint_badge_crest(
            painter,
            self.crest_space.x() + self.crest_space.width() * 0.5,
            self.crest_space.y() + self.crest_space.height() * 0.5,
            30.0,
            c1,
            c2,
            str(self.spec.get("icon") or "sparkle"),
        )
        painter.end()

    def update_theme(self, palette: dict):
        self._palette = palette
        dark = _is_dark_palette(palette)
        unlocked = bool(self.spec.get("unlocked"))
        self.title_lbl.setStyleSheet(
            f"font-size: 12px; font-weight: 700; color: {palette['on_surface'] if unlocked else palette['on_surface_variant']};"
        )
        self.val_lbl.setStyleSheet(
            f"font-size: 10px; font-weight: 700; color: {self.spec['c1'] if unlocked else palette['on_surface_variant']};"
        )
        self.bar.set_progress(
            int(self.spec.get("pct") or 0),
            self.spec["c1"],
            self.spec["c2"],
            dark=dark,
        )
        self.update()


class HomeDnaCard(QFrame):
    """Panel editorial de 2 columnas: Distribución por plataforma y Ritmo horario de escucha."""

    def __init__(self, palette: dict, parent=None):
        super().__init__(parent)
        self._palette = palette
        self._dna: dict = {"platforms": [], "dayparts": [], "top_daypart": "—", "music_pct": 0, "video_pct": 0, "has_data": False}
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setFixedHeight(148)

    def set_dna(self, dna: dict):
        self._dna = dict(dna or {})
        self.update()

    def update_theme(self, palette: dict):
        self._palette = palette
        self.update()

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        path = QPainterPath()
        path.addRoundedRect(rect, 20.0, 20.0)
        dark = _is_dark_palette(self._palette)
        bg = QColor("#09090D" if (dark and str(self._palette.get("surface")).lower() == "#000000") else self._palette["surface_container"])
        painter.fillPath(path, bg)

        rim = QColor(255, 255, 255, 20) if dark else QColor(0, 0, 0, 16)
        painter.setPen(QPen(rim, 1.0))
        painter.drawPath(path)

        w = rect.width()
        h = rect.height()
        split_x = w * 0.58 if w >= 660 else w - 24.0
        fg = QColor(self._palette["on_surface"])
        fg_var = QColor(self._palette["on_surface_variant"])
        pri = QColor(self._palette["primary"])

        # Columna izquierda: Plataformas y balance Audio/Video
        k_font = QFont(painter.font())
        k_font.setPointSize(8)
        k_font.setBold(True)
        painter.setFont(k_font)
        painter.setPen(fg_var)
        painter.drawText(QRectF(22.0, 16.0, split_x - 38.0, 18.0), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, "DISTRIBUCIÓN POR FUENTE")

        t_font = QFont(painter.font())
        t_font.setPointSize(11)
        t_font.setBold(True)
        painter.setFont(t_font)
        painter.setPen(fg)
        mv_txt = f"Audio {self._dna.get('music_pct', 0)}%  ·  Video {self._dna.get('video_pct', 0)}%" if self._dna.get("has_data") else "Reproduce contenido para analizar tu ADN"
        painter.drawText(QRectF(22.0, 34.0, split_x - 38.0, 24.0), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, mv_txt)

        bar_x, bar_y, bar_w, bar_h = 22.0, 72.0, max(120.0, split_x - 50.0), 12.0
        bar_rect = QRectF(bar_x, bar_y, bar_w, bar_h)
        bar_clip = QPainterPath()
        bar_clip.addRoundedRect(bar_rect, 6.0, 6.0)
        painter.save()
        painter.setClipPath(bar_clip)
        painter.fillRect(bar_rect, QColor(255, 255, 255, 24) if dark else QColor(0, 0, 0, 18))
        plats = list(self._dna.get("platforms") or [])
        cur_x = bar_x
        total_cnt = max(1, sum(int(p.get("count") or 0) for p in plats))
        for idx, p in enumerate(plats):
            seg_w = (bar_w - (cur_x - bar_x)) if idx == len(plats) - 1 else (bar_w * (int(p.get("count") or 0) / float(total_cnt)))
            if seg_w > 1.0:
                painter.fillRect(QRectF(cur_x, bar_y, seg_w, bar_h), QColor(str(p.get("color") or pri.name())))
                cur_x += seg_w + 1.5
        painter.restore()

        # Leyenda horizontal compacta
        l_font = QFont(painter.font())
        l_font.setPointSize(8)
        l_font.setBold(True)
        painter.setFont(l_font)
        fm_l = QFontMetrics(l_font)
        lx = 22.0
        ly = 104.0
        for p in plats:
            txt = f"{p.get('name', '')} {p.get('pct', 0)}%"
            tw = fm_l.horizontalAdvance(txt)
            if lx + tw + 24.0 > split_x - 10.0:
                break
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(str(p.get("color") or pri.name())))
            painter.drawEllipse(QRectF(lx, ly + 4.0, 8.0, 8.0))
            painter.setPen(fg_var)
            painter.drawText(QRectF(lx + 13.0, ly - 1.0, tw + 4.0, 18.0), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, txt)
            lx += tw + 28.0

        # Columna derecha: Ritmo horario (solo cuando hay ancho suficiente)
        if w >= 660:
            div_c = QColor(255, 255, 255, 16) if dark else QColor(0, 0, 0, 14)
            painter.setPen(QPen(div_c, 1.0))
            painter.drawLine(int(split_x), 20, int(split_x), int(h - 20))

            rx = split_x + 24.0
            rw = w - rx - 22.0
            painter.setFont(k_font)
            painter.setPen(fg_var)
            painter.drawText(QRectF(rx, 16.0, rw, 18.0), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, "RITMO DEL DÍA")

            painter.setFont(t_font)
            painter.setPen(fg)
            top_dp = str(self._dna.get("top_daypart") or "—")
            dp_title = f"Más activo: {top_dp}" if top_dp != "—" else "Sin horarios aún"
            painter.drawText(QRectF(rx, 34.0, rw, 24.0), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, dp_title)

            dayparts = list(self._dna.get("dayparts") or [])
            if dayparts:
                col_w = rw / float(len(dayparts))
                max_bar_h = 44.0
                base_y = 112.0
                for i, dp in enumerate(dayparts):
                    cx = rx + col_w * i + col_w * 0.5
                    bw = min(56.0, col_w * 0.58)
                    pct = max(0, min(100, int(dp.get("pct") or 0)))
                    bh = max(5.0, max_bar_h * (pct / 100.0))
                    is_top = (str(dp.get("label")) == top_dp and int(dp.get("count") or 0) > 0)
                    track_r = QRectF(cx - bw * 0.5, base_y - max_bar_h, bw, max_bar_h)
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.setBrush(QColor(255, 255, 255, 16) if dark else QColor(0, 0, 0, 12))
                    painter.drawRoundedRect(track_r, 6.0, 6.0)
                    if pct > 0:
                        fg_r = QRectF(cx - bw * 0.5, base_y - bh, bw, bh)
                        if is_top:
                            bg_grad = QLinearGradient(fg_r.left(), fg_r.top(), fg_r.left(), fg_r.bottom())
                            bg_grad.setColorAt(0.0, pri.lighter(115))
                            bg_grad.setColorAt(1.0, pri.darker(125))
                            painter.setBrush(bg_grad)
                        else:
                            muted = QColor(pri)
                            muted.setAlpha(115)
                            painter.setBrush(muted)
                        painter.drawRoundedRect(fg_r, 6.0, 6.0)
                    painter.setFont(l_font)
                    painter.setPen(fg if is_top else fg_var)
                    painter.drawText(QRectF(rx + col_w * i, base_y + 4.0, col_w, 18.0), Qt.AlignmentFlag.AlignCenter, f"{dp.get('label', '')}")
        painter.end()


class HomeHeaderBar(QWidget):
    """Encabezado editorial limpio y sereno con saludo personalizado y reloj en vivo."""
    continue_requested = pyqtSignal()
    downloads_requested = pyqtSignal()
    customize_requested = pyqtSignal()
    deps_requested = pyqtSignal()

    def __init__(self, palette: dict, parent=None):
        super().__init__(parent)
        self._palette = palette
        self._user_name = ""
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

        self.root_layout = QBoxLayout(QBoxLayout.Direction.LeftToRight, self)
        self.root_layout.setContentsMargins(0, 0, 0, 4)
        self.root_layout.setSpacing(14)

        text_col = QVBoxLayout()
        text_col.setSpacing(3)
        self.kicker_lbl = QLabel("TU ESPACIO MUSICAL")
        self.greeting_lbl = QLabel()
        self.meta_lbl = QLabel()
        self.meta_lbl.setWordWrap(True)
        text_col.addWidget(self.kicker_lbl)
        text_col.addWidget(self.greeting_lbl)
        text_col.addWidget(self.meta_lbl)
        self.root_layout.addLayout(text_col, 1)

        actions = QHBoxLayout()
        actions.setSpacing(8)
        self.deps_btn = QPushButton("")
        self.deps_btn.setProperty("class", "OutlineBtn")
        self.deps_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.deps_btn.clicked.connect(self.deps_requested.emit)
        self.deps_btn.hide()
        actions.addWidget(self.deps_btn)

        self.customize_btn = QPushButton("  Personalizar")
        self.customize_btn.setProperty("class", "OutlineBtn")
        self.customize_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.customize_btn.clicked.connect(self.customize_requested.emit)
        actions.addWidget(self.customize_btn)

        self.downloads_btn = QPushButton("  Descargas")
        self.downloads_btn.setProperty("class", "OutlineBtn")
        self.downloads_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.downloads_btn.clicked.connect(self.downloads_requested.emit)
        actions.addWidget(self.downloads_btn)

        self.continue_btn = QPushButton("  Continuar")
        self.continue_btn.setProperty("class", "FilledBtn")
        self.continue_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.continue_btn.clicked.connect(self.continue_requested.emit)
        self.continue_btn.hide()
        actions.addWidget(self.continue_btn)
        actions.setAlignment(Qt.AlignmentFlag.AlignBottom)
        self.root_layout.addLayout(actions, 0)

        self.refresh_clock()
        self.update_theme(palette)

    def set_user_name(self, name: str):
        self._user_name = str(name or "").strip()
        self.refresh_clock()

    def set_compact(self, compact: bool):
        self.root_layout.setDirection(
            QBoxLayout.Direction.TopToBottom if compact else QBoxLayout.Direction.LeftToRight
        )

    def set_summary(
        self,
        fav_count: int,
        hist_count: int,
        dl_count: int,
        dl_size: str,
        missing_deps: int,
        compact_meta: bool = False,
    ):
        now = datetime.datetime.now()
        parts = [f"{_spanish_date_text(now)}  ·  {now.strftime('%H:%M')}"]
        if compact_meta:
            parts.append("Tu espacio multimedia personal")
        else:
            if hist_count > 0:
                parts.append(f"{hist_count} reproducidos")
            if fav_count > 0:
                parts.append(f"{fav_count} favoritos")
            if dl_count > 0:
                parts.append(f"{dl_count} descargas ({dl_size})")
        self.meta_lbl.setText("   ·   ".join(parts))
        if missing_deps > 0:
            self.deps_btn.setText(f"Faltan {missing_deps} dep.")
            self.deps_btn.show()
        else:
            self.deps_btn.hide()

    def set_continue_visible(self, visible: bool):
        self.continue_btn.setVisible(bool(visible))

    def refresh_clock(self):
        greet = _greeting_for_hour(datetime.datetime.now().hour)
        self.greeting_lbl.setText(f"{greet}, {self._user_name}" if self._user_name else greet)

    def update_theme(self, palette: dict):
        self._palette = palette
        self.kicker_lbl.setStyleSheet(
            f"font-size: 10px; font-weight: 800; letter-spacing: 1.5px; color: {palette['primary']}; background: transparent;"
        )
        self.greeting_lbl.setStyleSheet(
            f"font-size: 34px; font-weight: 800; letter-spacing: -0.8px; color: {palette['on_surface']}; background: transparent;"
        )
        self.meta_lbl.setStyleSheet(
            f"font-size: 12px; font-weight: 500; color: {palette['on_surface_variant']}; background: transparent;"
        )
        self.customize_btn.setIcon(make_icon("sparkle", palette["primary"], 15))
        self.downloads_btn.setIcon(make_icon("download", palette["on_surface"], 15))
        self.continue_btn.setIcon(make_icon("play", palette["on_primary"], 15))


class _AmbientCoverLabel(QWidget):
    """Lienzo de portada con fondo desenfocado ambiental cacheado en pixmap (0% recomputo en scroll/hover)."""
    clicked = pyqtSignal()

    def __init__(self, width: int, height: int, radius: float = 16.0, parent=None):
        super().__init__(parent)
        self._pm: QPixmap | None = None
        self._cached_pm: QPixmap | None = None
        self._cached_key: tuple[int, int, int, int] = (0, 0, 0, 0)
        self._radius = float(radius)
        self._fallback_icon = "play"
        self._bg = QColor("#1D212B")
        self._fg = QColor("#B4BCC9")
        self._hovered = False
        self.setFixedSize(int(width), int(height))
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def set_pixmap(self, pm: QPixmap | None):
        self._pm = pm if (pm is not None and not pm.isNull()) else None
        self._cached_pm = None
        self._cached_key = (0, 0, 0, 0)
        self.update()

    def set_placeholder(self, icon_name: str, bg_hex: str, fg_hex: str):
        self._fallback_icon = icon_name
        self._bg = QColor(bg_hex)
        self._fg = QColor(fg_hex)
        self._cached_pm = None
        self._cached_key = (0, 0, 0, 0)
        self.update()

    def enterEvent(self, event):
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
        super().mouseReleaseEvent(event)

    def _ensure_cached_cover(self, w: int, h: int) -> QPixmap | None:
        if self._pm is None or w < 2 or h < 2:
            return None
        key = (w, h, int(self._pm.cacheKey()), int(self._bg.rgba()))
        if self._cached_pm is not None and self._cached_key == key:
            return self._cached_pm
        buf = QPixmap(w, h)
        buf.fill(Qt.GlobalColor.transparent)
        bp = QPainter(buf)
        bp.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        bp.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        _paint_ambient_cover(bp, QRectF(0.0, 0.0, float(w), float(h)), self._pm, radius=self._radius, fallback_bg=self._bg)
        bp.end()
        self._cached_pm = buf
        self._cached_key = key
        return buf

    def paintEvent(self, _event):
        painter = QPainter(self)
        w, h = self.width(), self.height()
        rect = QRectF(0.0, 0.0, float(w), float(h))
        if self._pm is not None:
            cached = self._ensure_cached_cover(w, h)
            if cached is not None:
                painter.drawPixmap(0, 0, cached)
        else:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            clip = QPainterPath()
            clip.addRoundedRect(rect, self._radius, self._radius)
            painter.fillPath(clip, self._bg)
            icon_pm = render_svg_pixmap(self._fallback_icon, self._fg.name(), 34)
            painter.drawPixmap(
                int((rect.width() - icon_pm.width()) * 0.5),
                int((rect.height() - icon_pm.height()) * 0.5),
                icon_pm,
            )

        if self._hovered:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            clip = QPainterPath()
            clip.addRoundedRect(rect, self._radius, self._radius)
            painter.save()
            painter.setClipPath(clip)
            painter.fillRect(rect, QColor(0, 0, 0, 72))
            play_bg = QRectF(rect.center().x() - 22.0, rect.center().y() - 22.0, 44.0, 44.0)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(255, 255, 255, 232))
            painter.drawEllipse(play_bg)
            play_icon = render_svg_pixmap("play", "#0F1116", 20)
            painter.drawPixmap(int(play_bg.x() + 13), int(play_bg.y() + 12), play_icon)
            painter.restore()
        painter.end()


class HomeSpotlightCard(QFrame):
    """Hero destacado premium: portada con desenfoque ambiental, brillo de cristal, Remix rápido y acciones directas."""
    play_requested = pyqtSignal(dict)
    remix_requested = pyqtSignal(dict)
    download_requested = pyqtSignal(dict)
    favorite_requested = pyqtSignal(dict)
    search_requested = pyqtSignal()

    ART_W = 262
    ART_H = 152
    CARD_H = 206

    def __init__(self, palette: dict, parent=None):
        super().__init__(parent)
        self._palette = palette
        self._item: dict | None = None
        self._is_fav = False
        self._ambient_color = QColor(palette["primary"])
        self.thumb_url = ""
        self.setObjectName("HomeSpotlightCard")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setFixedHeight(self.CARD_H)

        root = QHBoxLayout(self)
        root.setContentsMargins(22, 22, 24, 22)
        root.setSpacing(24)

        self.art_view = _AmbientCoverLabel(self.ART_W, self.ART_H, radius=18.0, parent=self)
        self.art_view.clicked.connect(self._on_action_click)
        root.addWidget(self.art_view, 0, Qt.AlignmentFlag.AlignVCenter)

        col = QVBoxLayout()
        col.setSpacing(6)
        col.addStretch(1)

        kicker_row = QHBoxLayout()
        kicker_row.setSpacing(8)
        self.kicker_lbl = QLabel("●  RETOMAR REPRODUCCIÓN")
        kicker_row.addWidget(self.kicker_lbl)
        self.dur_pill = QLabel("")
        self.dur_pill.hide()
        kicker_row.addWidget(self.dur_pill)
        kicker_row.addStretch(1)
        col.addLayout(kicker_row)

        self.title_lbl = QLabel("Tu biblioteca está lista")
        self.title_lbl.setWordWrap(True)
        self.title_lbl.setMaximumHeight(58)
        col.addWidget(self.title_lbl)

        self.meta_lbl = QLabel("Busca música, videos o podcasts desde la barra superior.")
        self.meta_lbl.setTextFormat(Qt.TextFormat.RichText)
        self.meta_lbl.setWordWrap(True)
        col.addWidget(self.meta_lbl)

        actions_row = QHBoxLayout()
        actions_row.setSpacing(8)
        actions_row.setContentsMargins(0, 10, 0, 0)

        self.action_btn = QPushButton("  Buscar")
        self.action_btn.setProperty("class", "FilledBtn")
        self.action_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.action_btn.setMinimumHeight(38)
        self.action_btn.clicked.connect(self._on_action_click)
        actions_row.addWidget(self.action_btn)

        self.remix_btn = QPushButton("  Remix")
        self.remix_btn.setProperty("class", "OutlineBtn")
        self.remix_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.remix_btn.setMinimumHeight(38)
        self.remix_btn.setToolTip("Crear radio infinita a partir de esta pista")
        self.remix_btn.clicked.connect(lambda: self.remix_requested.emit(self._item) if self._item else None)
        self.remix_btn.hide()
        actions_row.addWidget(self.remix_btn)

        self.dl_btn = QToolButton()
        self.dl_btn.setProperty("class", "IconBtn")
        self.dl_btn.setToolTip("Descargar")
        self.dl_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.dl_btn.clicked.connect(lambda: self.download_requested.emit(self._item) if self._item else None)
        self.dl_btn.hide()
        actions_row.addWidget(self.dl_btn)

        self.fav_btn = QToolButton()
        self.fav_btn.setProperty("class", "IconBtn")
        self.fav_btn.setToolTip("Guardar en Favoritos")
        self.fav_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.fav_btn.clicked.connect(lambda: self.favorite_requested.emit(self._item) if self._item else None)
        self.fav_btn.hide()
        actions_row.addWidget(self.fav_btn)

        actions_row.addStretch(1)
        col.addLayout(actions_row)
        col.addStretch(1)
        root.addLayout(col, 1)

        self.update_theme(palette)

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        path = QPainterPath()
        path.addRoundedRect(rect, 24.0, 24.0)

        dark = _is_dark_palette(self._palette)
        base = QColor("#0A0A0E" if (dark and str(self._palette.get("surface")).lower() == "#000000") else self._palette["surface_container"])
        painter.fillPath(path, base)

        tint = QColor(self._ambient_color)
        tint.setAlpha(92 if dark else 44)
        glow_l = QRadialGradient(rect.width() * 0.16, rect.height() * 0.48, rect.width() * 0.70)
        glow_l.setColorAt(0.0, tint)
        glow_l.setColorAt(1.0, QColor(0, 0, 0, 0))

        glow_r = QRadialGradient(rect.width() * 0.88, rect.height() * 0.15, rect.width() * 0.45)
        pri_t = QColor(self._palette["primary"])
        pri_t.setAlpha(34 if dark else 16)
        glow_r.setColorAt(0.0, pri_t)
        glow_r.setColorAt(1.0, QColor(0, 0, 0, 0))

        sheen = QLinearGradient(0.0, 0.0, 0.0, rect.height())
        sheen.setColorAt(0.0, QColor(255, 255, 255, 18 if dark else 52))
        sheen.setColorAt(0.45, QColor(255, 255, 255, 0))

        painter.save()
        painter.setClipPath(path)
        painter.fillRect(rect, glow_l)
        painter.fillRect(rect, glow_r)
        painter.fillRect(rect, sheen)
        painter.restore()

        rim = QColor(self._ambient_color) if dark else QColor(0, 0, 0, 20)
        if dark:
            rim.setAlpha(68)
        painter.setPen(QPen(rim, 1.0))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawPath(path)
        painter.end()

    def _on_action_click(self):
        if self._item is not None:
            self.play_requested.emit(self._item)
        else:
            self.search_requested.emit()

    def set_favorite(self, is_fav: bool):
        self._is_fav = bool(is_fav)
        if self._is_fav:
            self.fav_btn.setIcon(make_icon("heart", "#E53935", 18))
            self.fav_btn.setToolTip("Quitar de Favoritos")
        else:
            self.fav_btn.setIcon(make_icon("heart_outline", self._palette["on_surface_variant"], 18))
            self.fav_btn.setToolTip("Guardar en Favoritos")

    def set_item(
        self,
        item: dict | None,
        kicker: str = "RETOMAR REPRODUCCIÓN",
        pm: QPixmap | None = None,
        is_fav: bool = False,
    ):
        self._item = item
        self._is_fav = bool(is_fav)
        if item is None:
            self.thumb_url = ""
            self._ambient_color = QColor(self._palette["primary"])
            self.kicker_lbl.setText("BIENVENIDO A NIKI")
            self.dur_pill.hide()
            self.title_lbl.setText("Tu biblioteca está lista")
            self.meta_lbl.setText("Busca música, videos o podcasts desde la barra superior.")
            self.action_btn.setText("  Buscar")
            self.remix_btn.hide()
            self.dl_btn.hide()
            self.fav_btn.hide()
            self.art_view.set_pixmap(None)
            self.art_view.set_placeholder("search", self._palette["surface_container_high"], self._palette["on_surface_variant"])
            self.update_theme(self._palette)
            return

        import html as _html

        self.thumb_url = str(item.get("thumbnail") or "").strip()
        self.kicker_lbl.setText(f"●  {kicker}")
        dur_txt = str(item.get("duration_text") or "").strip()
        if dur_txt:
            self.dur_pill.setText(dur_txt)
            self.dur_pill.show()
        else:
            self.dur_pill.hide()

        title = str(item.get("title") or "Sin título")
        self.title_lbl.setText(title if len(title) <= 82 else title[:79] + "…")
        self.title_lbl.setToolTip(title)

        pcolor = str(item.get("platform_color") or self._palette["primary"])
        artist = _html.escape(str(item.get("artist") or "").strip())
        pname = _html.escape(str(item.get("platform_name") or "").strip())
        if artist and pname:
            self.meta_lbl.setText(f"{artist}  &nbsp;·&nbsp;  <span style='color:{pcolor};'>●</span> {pname}")
        elif artist:
            self.meta_lbl.setText(artist)
        elif pname:
            self.meta_lbl.setText(f"<span style='color:{pcolor};'>●</span> {pname}")
        else:
            self.meta_lbl.setText("Listo para reproducir")

        self.action_btn.setText("  Reproducir")
        self.remix_btn.show()
        self.dl_btn.setVisible(bool(item.get("downloadable", True) and not item.get("local_path")))
        self.fav_btn.show()
        if pm is not None and not pm.isNull():
            self.set_thumbnail_pixmap(pm)
        else:
            self._ambient_color = QColor(pcolor)
            self.art_view.set_pixmap(None)
            self.art_view.set_placeholder(
                "music_note" if item.get("kind") == "music" else "play",
                self._palette["surface_container_high"],
                self._palette["on_surface_variant"],
            )
        self.update_theme(self._palette)

    def set_thumbnail_pixmap(self, pm: QPixmap):
        if pm is None or pm.isNull():
            return
        self._ambient_color = _extract_dominant_color(pm, self._palette["primary"])
        self.art_view.set_pixmap(pm)
        self.update()

    def update_theme(self, palette: dict):
        self._palette = palette
        dark = _is_dark_palette(palette)
        self.setStyleSheet("QFrame#HomeSpotlightCard { background: transparent; border: none; }")
        self.kicker_lbl.setStyleSheet(
            f"font-size: 10px; font-weight: 800; letter-spacing: 1.1px; color: {palette['primary']}; background: transparent;"
        )
        pill_bg = "rgba(255, 255, 255, 22)" if dark else "rgba(0, 0, 0, 14)"
        self.dur_pill.setStyleSheet(
            f"font-size: 10px; font-weight: 700; color: {palette['on_surface']}; "
            f"background-color: {pill_bg}; border-radius: 8px; padding: 2px 8px;"
        )
        self.title_lbl.setStyleSheet(
            f"font-size: 20px; font-weight: 800; letter-spacing: -0.3px; color: {palette['on_surface']}; background: transparent;"
        )
        self.meta_lbl.setStyleSheet(
            f"font-size: 12px; font-weight: 500; color: {palette['on_surface_variant']}; background: transparent;"
        )
        icon_name = "play" if self._item is not None else "search"
        self.action_btn.setIcon(make_icon(icon_name, palette["on_primary"], 15))
        self.remix_btn.setIcon(make_icon("shuffle", palette["on_surface"], 14))
        self.dl_btn.setIcon(make_icon("download", palette["on_surface_variant"], 18))
        self.set_favorite(self._is_fav)
        self.update()


class HomeTopArtistCard(QFrame):
    """Tarjeta destacada premium de tu Artista/Canal #1 con insignia de oyente, backdrop real y barra vectorial."""
    open_channel_requested = pyqtSignal(dict)
    play_mix_requested = pyqtSignal(dict)

    CARD_H = 206

    def __init__(self, palette: dict, parent=None):
        super().__init__(parent)
        self._palette = palette
        self._artist: dict | None = None
        self._badge: dict | None = None
        self._avatar_pm: QPixmap | None = None
        self._cached_blur_pm: QPixmap | None = None
        self._cached_blur_key: tuple[int, int, int] = (0, 0, 0)
        self._share_pct = 0
        self._ambient_color = QColor(palette["primary"])
        self.avatar_url = ""
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setFixedHeight(self.CARD_H)
        self.setMinimumWidth(290)

        root = QHBoxLayout(self)
        root.setContentsMargins(22, 20, 22, 20)
        root.setSpacing(18)

        self.avatar_widget = HomeRingAvatarWidget(size=96, ring_width=3.2, parent=self)
        self.avatar_widget.setCursor(Qt.CursorShape.PointingHandCursor)
        self.avatar_widget.mouseReleaseEvent = self._on_open_click
        root.addWidget(self.avatar_widget, 0, Qt.AlignmentFlag.AlignVCenter)

        col = QVBoxLayout()
        col.setSpacing(4)
        col.addStretch(1)

        k_row = QHBoxLayout()
        k_row.setSpacing(8)
        self.kicker_lbl = QLabel("TU ARTISTA #1")
        k_row.addWidget(self.kicker_lbl)
        k_row.addStretch(1)
        col.addLayout(k_row)

        self.name_lbl = QLabel("Aún sin datos")
        self.name_lbl.setWordWrap(True)
        self.name_lbl.setMaximumHeight(44)
        col.addWidget(self.name_lbl)

        self.sub_lbl = QLabel("Reproduce música o videos para ver tu favorito")
        self.sub_lbl.setWordWrap(True)
        col.addWidget(self.sub_lbl)

        bar_row = QHBoxLayout()
        bar_row.setSpacing(8)
        self.share_bar = _SleekProgressBar(height=6, parent=self)
        self.share_bar.hide()
        self.share_pct_lbl = QLabel("")
        self.share_pct_lbl.hide()
        bar_row.addWidget(self.share_bar, 1)
        bar_row.addWidget(self.share_pct_lbl)
        col.addSpacing(3)
        col.addLayout(bar_row)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        btn_row.setContentsMargins(0, 8, 0, 0)

        self.mix_btn = QPushButton("  Mix")
        self.mix_btn.setProperty("class", "FilledBtn")
        self.mix_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.mix_btn.setMinimumHeight(34)
        self.mix_btn.clicked.connect(lambda: self.play_mix_requested.emit(self._artist) if self._artist else None)
        btn_row.addWidget(self.mix_btn)

        self.channel_btn = QPushButton("Canal")
        self.channel_btn.setProperty("class", "OutlineBtn")
        self.channel_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.channel_btn.setMinimumHeight(34)
        self.channel_btn.clicked.connect(lambda: self.open_channel_requested.emit(self._artist) if self._artist else None)
        btn_row.addWidget(self.channel_btn)
        btn_row.addStretch(1)

        col.addLayout(btn_row)
        col.addStretch(1)
        root.addLayout(col, 1)
        self.update_theme(palette)

    def _on_open_click(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self._artist is not None:
            self.open_channel_requested.emit(self._artist)

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        path = QPainterPath()
        path.addRoundedRect(rect, 24.0, 24.0)

        dark = _is_dark_palette(self._palette)
        base = QColor("#0A0A0E" if (dark and str(self._palette.get("surface")).lower() == "#000000") else self._palette["surface_container"])
        painter.fillPath(path, base)

        painter.save()
        painter.setClipPath(path)
        if self._avatar_pm is not None and not self._avatar_pm.isNull():
            bw, bh = max(1, int(rect.width())), max(1, int(rect.height()))
            bkey = (bw, bh, int(self._avatar_pm.cacheKey()))
            if self._cached_blur_pm is None or self._cached_blur_key != bkey:
                tiny = self._avatar_pm.scaled(18, 18, Qt.AspectRatioMode.IgnoreAspectRatio, Qt.TransformationMode.SmoothTransformation)
                self._cached_blur_pm = tiny.scaled(bw, bh, Qt.AspectRatioMode.IgnoreAspectRatio, Qt.TransformationMode.SmoothTransformation)
                self._cached_blur_key = bkey
            painter.setOpacity(0.28 if dark else 0.14)
            painter.drawPixmap(0, 0, self._cached_blur_pm)
            painter.setOpacity(1.0)

        tint = QColor(self._ambient_color)
        tint.setAlpha(98 if dark else 48)
        glow = QRadialGradient(rect.width() * 0.22, rect.height() * 0.5, rect.width() * 0.78)
        glow.setColorAt(0.0, tint)
        glow.setColorAt(1.0, QColor(0, 0, 0, 0))
        painter.fillRect(rect, glow)

        sheen = QLinearGradient(0.0, 0.0, 0.0, rect.height())
        sheen.setColorAt(0.0, QColor(255, 255, 255, 20 if dark else 52))
        sheen.setColorAt(0.45, QColor(255, 255, 255, 0))
        painter.fillRect(rect, sheen)
        painter.restore()

        rim = QColor(self._badge["c1"] if self._badge else self._ambient_color)
        rim.setAlpha(92 if dark else 42)
        painter.setPen(QPen(rim, 1.0))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawPath(path)

        if self._badge is not None:
            _paint_badge_crest(
                painter,
                rect.width() - 28.0,
                28.0,
                30.0,
                self._badge["c1"],
                self._badge["c2"],
                str(self._badge.get("icon") or "sparkle"),
            )
        painter.end()

    def set_artist(self, artist: dict | None, total_plays: int = 0, pm: QPixmap | None = None):
        self._artist = artist
        if artist is None:
            self.avatar_url = ""
            self._avatar_pm = None
            self._badge = None
            self._share_pct = 0
            self._ambient_color = QColor(self._palette["primary"])
            self.kicker_lbl.setText("TU ARTISTA #1")
            self.name_lbl.setText("Aún sin datos")
            self.sub_lbl.setText("Reproduce música o videos para desbloquear tu insignia #1.")
            self.share_bar.hide()
            self.share_pct_lbl.hide()
            self.mix_btn.hide()
            self.channel_btn.hide()
            self.avatar_widget.set_accent(self._palette["primary"])
            self.avatar_widget.set_avatar(None, "N")
            self.update()
            return

        name = str(artist.get("name") or "Artista")
        self.avatar_url = str(artist.get("avatar") or artist.get("fallback_thumb") or "").strip()
        plays = int(artist.get("plays") or 0)
        favs = int(artist.get("favs") or 0)
        dur_sec = int(artist.get("duration_sec") or 0)
        pct = int(round((plays * 100.0) / max(1, total_plays))) if (total_plays > 0 and plays > 0) else 0
        self._share_pct = max(0, min(100, pct))
        self._badge = _compute_artist_badge(plays, favs, dur_sec, self._share_pct)
        self.kicker_lbl.setText(f"★  {self._badge['tag']}")
        self.name_lbl.setText(name if len(name) <= 30 else name[:27] + "…")
        self.name_lbl.setToolTip(name)

        meta_parts: list[str] = []
        if plays > 0:
            meta_parts.append(f"{plays} repr.")
        if dur_sec >= 60:
            meta_parts.append(_format_listen_duration(dur_sec))
        if artist.get("subscribers_text"):
            meta_parts.append(str(artist["subscribers_text"]))
        elif artist.get("platform_name"):
            meta_parts.append(str(artist["platform_name"]))
        self.sub_lbl.setText("  ·  ".join(meta_parts) or "Destacado en tu biblioteca")
        if pct > 0:
            self.share_bar.show()
            self.share_pct_lbl.setText(f"{self._share_pct}% de tu historial")
            self.share_pct_lbl.show()
        else:
            self.share_bar.hide()
            self.share_pct_lbl.hide()
        self.mix_btn.show()
        self.channel_btn.show()

        if pm is not None and not pm.isNull():
            self.set_avatar_pixmap(pm)
        else:
            self._avatar_pm = None
            self._ambient_color = QColor(artist.get("platform_color") or self._palette["primary"])
            self.avatar_widget.set_accent(self._badge["c1"])
            self.avatar_widget.set_avatar(None, name)
            self._apply_accent_bar()
        self.update()

    def _apply_accent_bar(self):
        dark = _is_dark_palette(self._palette)
        c1 = self._badge["c1"] if self._badge else self._palette["primary"]
        c2 = self._badge["c2"] if self._badge else self._ambient_color.lighter(125).name()
        self.share_bar.set_progress(self._share_pct, c1, c2, dark=dark)
        self.share_pct_lbl.setStyleSheet(f"font-size: 10px; font-weight: 700; color: {c1}; background: transparent;")
        self.kicker_lbl.setStyleSheet(
            f"font-size: 10px; font-weight: 800; letter-spacing: 1.0px; color: {c1}; background: transparent;"
        )

    def set_avatar_pixmap(self, pm: QPixmap):
        if pm is None or pm.isNull():
            return
        self._avatar_pm = pm
        self._ambient_color = _extract_dominant_color(pm, self._palette["primary"])
        self.avatar_widget.set_accent(self._badge["c1"] if self._badge else self._ambient_color)
        name = str((self._artist or {}).get("name") or "N")
        self.avatar_widget.set_avatar(pm, name)
        self._apply_accent_bar()
        self.update()

    def update_theme(self, palette: dict):
        self._palette = palette
        self.name_lbl.setStyleSheet(
            f"font-size: 21px; font-weight: 800; letter-spacing: -0.3px; color: {palette['on_surface']}; background: transparent;"
        )
        self.sub_lbl.setStyleSheet(
            f"font-size: 11.5px; font-weight: 500; color: {palette['on_surface_variant']}; background: transparent;"
        )
        self.mix_btn.setIcon(make_icon("play", palette["on_primary"], 14))
        self.avatar_widget.set_bg(palette["surface_container_high"])
        self._apply_accent_bar()
        self.update()


class HomeStatCard(QFrame):
    """Tarjeta bento premium con halo de color, brillo superior y barra vectorial opcional."""
    clicked = pyqtSignal()

    def __init__(self, icon_name: str, label: str, palette: dict, accent_hex: str | None = None, parent=None):
        super().__init__(parent)
        self._icon_name = icon_name
        self._palette = palette
        self._accent_hex = accent_hex
        self._progress_pct = -1
        self._hovered = False
        self.setObjectName("HomeStatCard")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setFixedHeight(96)

        lay = QHBoxLayout(self)
        lay.setContentsMargins(16, 12, 16, 12)
        lay.setSpacing(14)

        self.icon_lbl = QLabel()
        self.icon_lbl.setFixedSize(44, 44)
        self.icon_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(self.icon_lbl, 0, Qt.AlignmentFlag.AlignVCenter)

        col = QVBoxLayout()
        col.setSpacing(1)
        col.addStretch(1)
        self.value_lbl = QLabel("0")
        self.label_lbl = QLabel(label)
        self.sub_lbl = QLabel("")
        self.mini_bar = _SleekProgressBar(height=4, parent=self)
        self.mini_bar.hide()
        col.addWidget(self.value_lbl)
        col.addWidget(self.label_lbl)
        col.addWidget(self.sub_lbl)
        col.addSpacing(2)
        col.addWidget(self.mini_bar)
        col.addStretch(1)
        lay.addLayout(col, 1)

        self.update_theme(palette)

    def enterEvent(self, event):
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        path = QPainterPath()
        path.addRoundedRect(rect, 18.0, 18.0)

        dark = _is_dark_palette(self._palette)
        base_hex = "#0B0B0F" if (dark and str(self._palette.get("surface")).lower() == "#000000") else self._palette["surface_container"]
        bg = QColor(self._palette["surface_container_high"] if self._hovered else base_hex)
        painter.fillPath(path, bg)

        accent = QColor(self._accent_hex or self._palette["primary"])
        accent.setAlpha(56 if self._hovered else (32 if dark else 22))
        glow = QRadialGradient(38.0, rect.height() * 0.5, rect.width() * 0.58)
        glow.setColorAt(0.0, accent)
        glow.setColorAt(1.0, QColor(0, 0, 0, 0))
        painter.save()
        painter.setClipPath(path)
        painter.fillRect(rect, glow)
        painter.restore()

        if self._hovered:
            rim = QColor(self._accent_hex or self._palette["primary"])
            rim.setAlpha(140)
        else:
            rim = QColor(255, 255, 255, 18) if dark else QColor(0, 0, 0, 14)
        painter.setPen(QPen(rim, 1.0))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawPath(path)
        painter.end()

    def set_data(self, value: str, sub: str = "", accent_hex: str | None = None, progress_pct: int = -1):
        self.value_lbl.setText(str(value))
        self.sub_lbl.setText(str(sub))
        self.sub_lbl.setVisible(bool(sub))
        self._progress_pct = int(progress_pct)
        if 0 <= self._progress_pct <= 100:
            self.mini_bar.show()
        else:
            self.mini_bar.hide()
        if accent_hex is not None:
            self._accent_hex = accent_hex
        self.update_theme(self._palette)

    def update_theme(self, palette: dict):
        self._palette = palette
        dark = _is_dark_palette(palette)
        accent = self._accent_hex or palette["primary"]
        ac = QColor(accent)
        icon_bg = f"rgba({ac.red()}, {ac.green()}, {ac.blue()}, {48 if dark else 34})"
        self.icon_lbl.setStyleSheet(f"background-color: {icon_bg}; border-radius: 14px;")
        self.icon_lbl.setPixmap(render_svg_pixmap(self._icon_name, accent, 20))
        self.value_lbl.setStyleSheet(
            f"font-size: 22px; font-weight: 800; letter-spacing: -0.4px; color: {palette['on_surface']};"
        )
        self.label_lbl.setStyleSheet(
            f"font-size: 11px; font-weight: 600; color: {palette['on_surface_variant']};"
        )
        self.sub_lbl.setStyleSheet(f"font-size: 10px; color: {palette['on_surface_variant']};")
        if 0 <= self._progress_pct <= 100:
            self.mini_bar.set_progress(self._progress_pct, accent, dark=dark)
        self.update()

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
        super().mouseReleaseEvent(event)


class HomeCreatorTile(QFrame):
    """Tarjeta de artista/canal con aura ambiental, rango editorial e insignia metálica."""
    clicked = pyqtSignal(dict)

    def __init__(self, data: dict, palette: dict, subtitle: str = "", rank: int = 0, badge: dict | None = None, parent=None):
        super().__init__(parent)
        self.data = data
        self._palette = palette
        self._rank = int(rank)
        self._badge = badge or _compute_artist_badge(
            int(data.get("plays") or 0),
            int(data.get("favs") or 0),
            int(data.get("duration_sec") or 0),
        )
        self._hovered = False
        self._ambient_color = QColor(str(self._badge.get("c1") or data.get("platform_color") or palette["primary"]))
        self.thumb_url = str(data.get("avatar") or data.get("fallback_thumb") or "").strip()
        self.setObjectName("HomeCreatorTile")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setMinimumWidth(134)
        self.setFixedHeight(186)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 22, 10, 14)
        lay.setSpacing(5)
        lay.setAlignment(Qt.AlignmentFlag.AlignHCenter)

        name = str(data.get("name") or "Canal")
        self.avatar_widget = HomeRingAvatarWidget(size=78, ring_width=2.8, parent=self)
        self.avatar_widget.set_accent(self._ambient_color)
        self.avatar_widget.set_avatar(None, name)
        lay.addWidget(self.avatar_widget, alignment=Qt.AlignmentFlag.AlignHCenter)

        self.name_lbl = QLabel(name if len(name) <= 18 else name[:15] + "…")
        self.name_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.name_lbl.setToolTip(name)
        lay.addWidget(self.name_lbl)

        self.sub_lbl = QLabel(subtitle)
        self.sub_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(self.sub_lbl)

        self.tier_lbl = QLabel(str(self._badge.get("short") or "FAN"))
        self.tier_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(self.tier_lbl)

        self.update_theme(palette)

    def enterEvent(self, event):
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        path = QPainterPath()
        path.addRoundedRect(rect, 20.0, 20.0)

        dark = _is_dark_palette(self._palette)
        base_hex = "#0B0B0F" if (dark and str(self._palette.get("surface")).lower() == "#000000") else self._palette["surface_container"]
        bg = QColor(self._palette["surface_container_high"] if self._hovered else base_hex)
        painter.fillPath(path, bg)

        tint = QColor(self._ambient_color)
        tint.setAlpha(72 if self._hovered else (40 if dark else 24))
        glow = QRadialGradient(rect.width() * 0.5, 58.0, rect.width() * 0.78)
        glow.setColorAt(0.0, tint)
        glow.setColorAt(1.0, QColor(0, 0, 0, 0))
        painter.save()
        painter.setClipPath(path)
        painter.fillRect(rect, glow)
        painter.restore()

        rim = QColor(self._ambient_color) if self._hovered else (QColor(255, 255, 255, 18) if dark else QColor(0, 0, 0, 12))
        if self._hovered:
            rim.setAlpha(155)
        painter.setPen(QPen(rim, 1.0))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawPath(path)

        if self._rank >= 1:
            rf = QFont(painter.font())
            rf.setPointSize(8)
            rf.setBold(True)
            painter.setFont(rf)
            painter.setPen(QColor(self._palette["on_surface_variant"]))
            painter.drawText(QRectF(12.0, 10.0, 28.0, 18.0), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, f"{self._rank:02d}")

        if self._badge is not None:
            _paint_badge_crest(
                painter,
                rect.width() - 21.0,
                21.0,
                22.0,
                self._badge["c1"],
                self._badge["c2"],
                str(self._badge.get("icon") or "sparkle"),
            )
        painter.end()

    def set_thumbnail_pixmap(self, pm: QPixmap):
        if pm is None or pm.isNull():
            return
        self._ambient_color = _extract_dominant_color(pm, self._badge["c1"])
        self.avatar_widget.set_accent(self._badge["c1"])
        self.avatar_widget.set_avatar(pm, str(self.data.get("name") or "C"))
        self.update()

    def update_theme(self, palette: dict):
        self._palette = palette
        self.avatar_widget.set_bg(palette["surface_container_high"])
        self.name_lbl.setStyleSheet(f"font-size: 12.5px; font-weight: 700; color: {palette['on_surface']};")
        self.sub_lbl.setStyleSheet(f"font-size: 10px; font-weight: 500; color: {palette['on_surface_variant']};")
        self.tier_lbl.setStyleSheet(
            f"font-size: 8.5px; font-weight: 800; letter-spacing: 0.8px; color: {self._badge['c1']};"
        )
        self.update()

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit(self.data)
        super().mouseReleaseEvent(event)


class HomeSubscriptionPill(QFrame):
    """Cápsula horizontal compacta para canales suscritos (evita cajas vacías enormes)."""
    clicked = pyqtSignal(dict)

    def __init__(self, data: dict, palette: dict, subtitle: str = "Suscrito", parent=None):
        super().__init__(parent)
        self.data = data
        self._palette = palette
        self._hovered = False
        self._ambient_color = QColor(str(data.get("platform_color") or palette["primary"]))
        self.thumb_url = str(data.get("avatar") or data.get("fallback_thumb") or "").strip()
        self.setObjectName("HomeSubPill")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setFixedHeight(72)

        lay = QHBoxLayout(self)
        lay.setContentsMargins(12, 10, 16, 10)
        lay.setSpacing(12)

        name = str(data.get("name") or "Canal")
        self.avatar_widget = HomeRingAvatarWidget(size=48, ring_width=2.0, parent=self)
        self.avatar_widget.set_accent(self._ambient_color)
        self.avatar_widget.set_avatar(None, name)
        lay.addWidget(self.avatar_widget)

        col = QVBoxLayout()
        col.setSpacing(1)
        col.addStretch(1)
        self.name_lbl = QLabel(name if len(name) <= 26 else name[:23] + "…")
        self.name_lbl.setToolTip(name)
        self.sub_lbl = QLabel(subtitle)
        col.addWidget(self.name_lbl)
        col.addWidget(self.sub_lbl)
        col.addStretch(1)
        lay.addLayout(col, 1)

        self.arrow_lbl = QLabel("›")
        self.arrow_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(self.arrow_lbl)

        self.update_theme(palette)

    def enterEvent(self, event):
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        path = QPainterPath()
        path.addRoundedRect(rect, 18.0, 18.0)

        dark = _is_dark_palette(self._palette)
        bg = QColor(self._palette["surface_container_high"] if self._hovered else self._palette["surface_container"])
        painter.fillPath(path, bg)

        tint = QColor(self._ambient_color)
        tint.setAlpha(58 if self._hovered else (30 if dark else 18))
        glow = QRadialGradient(34.0, rect.height() * 0.5, rect.width() * 0.55)
        glow.setColorAt(0.0, tint)
        glow.setColorAt(1.0, QColor(0, 0, 0, 0))
        painter.save()
        painter.setClipPath(path)
        painter.fillRect(rect, glow)
        painter.restore()

        rim = QColor(self._ambient_color) if self._hovered else (QColor(255, 255, 255, 16) if dark else QColor(0, 0, 0, 12))
        if self._hovered:
            rim.setAlpha(140)
        painter.setPen(QPen(rim, 1.0))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawPath(path)
        painter.end()

    def set_thumbnail_pixmap(self, pm: QPixmap):
        if pm is None or pm.isNull():
            return
        self._ambient_color = _extract_dominant_color(pm, self._palette["primary"])
        self.avatar_widget.set_accent(self._ambient_color)
        self.avatar_widget.set_avatar(pm, str(self.data.get("name") or "C"))
        self.update()

    def update_theme(self, palette: dict):
        self._palette = palette
        self.avatar_widget.set_bg(palette["surface_container_high"])
        self.name_lbl.setStyleSheet(f"font-size: 13px; font-weight: 700; color: {palette['on_surface']};")
        self.sub_lbl.setStyleSheet(f"font-size: 11px; color: {palette['on_surface_variant']};")
        self.arrow_lbl.setStyleSheet(f"font-size: 20px; font-weight: 600; color: {palette['on_surface_variant']};")
        self.update()

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit(self.data)
        super().mouseReleaseEvent(event)


def _format_played_at_label(played_at: str) -> str:
    raw = str(played_at or "").strip()
    if not raw:
        return ""
    try:
        dt = datetime.datetime.fromisoformat(raw)
    except ValueError:
        return ""
    today = datetime.date.today()
    d = dt.date()
    if d == today:
        return f"Hoy {dt.strftime('%H:%M')}"
    if d == today - datetime.timedelta(days=1):
        return f"Ayer {dt.strftime('%H:%M')}"
    return dt.strftime("%d/%m")


class HomeHistoryRow(QFrame):
    """Fila editorial limpia de historial rápido con separador sutil y punto de plataforma."""
    play_requested = pyqtSignal(dict)
    favorite_requested = pyqtSignal(dict)

    THUMB_W = 86
    THUMB_H = 48

    def __init__(self, index_num: int, item: dict, is_fav: bool, palette: dict, show_divider: bool = True, parent=None):
        super().__init__(parent)
        self.item = item
        self._is_fav = bool(is_fav)
        self._palette = palette
        self._show_divider = bool(show_divider)
        self.thumb_url = str(item.get("thumbnail") or "").strip()
        self.setObjectName("HomeHistoryRow")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedHeight(64)

        lay = QHBoxLayout(self)
        lay.setContentsMargins(12, 6, 12, 6)
        lay.setSpacing(13)

        self.idx_lbl = QLabel(f"{index_num:02d}")
        self.idx_lbl.setFixedWidth(22)
        self.idx_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(self.idx_lbl)

        self.thumb_view = _AmbientCoverLabel(self.THUMB_W, self.THUMB_H, radius=10.0, parent=self)
        self.thumb_view.clicked.connect(lambda: self.play_requested.emit(self.item))
        lay.addWidget(self.thumb_view)

        col = QVBoxLayout()
        col.setSpacing(2)
        title = str(item.get("title") or "Sin título")
        self.title_lbl = QLabel(title if len(title) <= 68 else title[:65] + "…")
        self.title_lbl.setToolTip(title)
        self.sub_lbl = QLabel()
        self.sub_lbl.setTextFormat(Qt.TextFormat.RichText)
        self._refresh_meta_text()
        col.addWidget(self.title_lbl)
        col.addWidget(self.sub_lbl)
        lay.addLayout(col, 1)

        self.dur_lbl = QLabel(str(item.get("duration_text") or ""))
        self.dur_lbl.setFixedWidth(48)
        self.dur_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        lay.addWidget(self.dur_lbl)

        self.fav_btn = QToolButton()
        self.fav_btn.setProperty("class", "IconBtn")
        self.fav_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.fav_btn.clicked.connect(lambda: self.favorite_requested.emit(self.item))
        lay.addWidget(self.fav_btn)

        self.play_btn = QToolButton()
        self.play_btn.setProperty("class", "IconBtn")
        self.play_btn.setToolTip("Reproducir")
        self.play_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.play_btn.clicked.connect(lambda: self.play_requested.emit(self.item))
        lay.addWidget(self.play_btn)

        self.update_theme(palette)

    def _refresh_meta_text(self):
        import html as _html

        pcolor = str(self.item.get("platform_color") or self._palette["primary"])
        parts: list[str] = []
        artist = str(self.item.get("artist") or "").strip()
        pname = str(self.item.get("platform_name") or "").strip()
        if artist:
            parts.append(_html.escape(artist))
        if pname:
            parts.append(f"<span style='color:{pcolor};'>●</span> {_html.escape(pname)}")
        when_txt = _format_played_at_label(str(self.item.get("played_at") or ""))
        if when_txt:
            parts.append(_html.escape(when_txt))
        try:
            p_cnt = int(self.item.get("play_count") or 0)
        except (TypeError, ValueError):
            p_cnt = 0
        if p_cnt >= 2:
            parts.append(f"<b>×{p_cnt}</b>")
        self.sub_lbl.setText("  ·  ".join(parts))

    def paintEvent(self, event):
        super().paintEvent(event)
        if self._show_divider:
            painter = QPainter(self)
            div_c = QColor(255, 255, 255, 13) if _is_dark_palette(self._palette) else QColor(0, 0, 0, 12)
            painter.setPen(QPen(div_c, 1.0))
            painter.drawLine(50, self.height() - 1, self.width() - 16, self.height() - 1)
            painter.end()

    def set_thumbnail_pixmap(self, pm: QPixmap):
        if pm is None or pm.isNull():
            return
        self.thumb_view.set_pixmap(pm)

    def set_favorite(self, is_fav: bool):
        self._is_fav = bool(is_fav)
        if self._is_fav:
            self.fav_btn.setIcon(make_icon("heart", "#E53935", 17))
            self.fav_btn.setToolTip("Quitar de Favoritos")
        else:
            self.fav_btn.setIcon(make_icon("heart_outline", self._palette["on_surface_variant"], 17))
            self.fav_btn.setToolTip("Guardar en Favoritos")

    def update_theme(self, palette: dict):
        self._palette = palette
        self.idx_lbl.setStyleSheet(f"font-size: 11px; font-weight: 700; color: {palette['on_surface_variant']};")
        self.thumb_view.set_placeholder(
            "music_note" if self.item.get("kind") == "music" else "play",
            palette["surface_container_high"],
            self.item.get("platform_color") or palette["primary"],
        )
        self.title_lbl.setStyleSheet(f"font-size: 13px; font-weight: 600; color: {palette['on_surface']};")
        self.sub_lbl.setStyleSheet(f"font-size: 11px; color: {palette['on_surface_variant']};")
        self._refresh_meta_text()
        self.dur_lbl.setStyleSheet(f"font-size: 11px; font-weight: 600; color: {palette['on_surface_variant']};")
        self.play_btn.setIcon(make_icon("play", palette["primary"], 18))
        self.set_favorite(self._is_fav)
        self.update()

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.play_requested.emit(self.item)
        super().mouseReleaseEvent(event)


class HomeCustomizeDialog(QDialog):
    """Panel de personalización de la página de Inicio."""
    settings_changed = pyqtSignal(str, dict)
    theme_changed = pyqtSignal(str)
    accent_changed = pyqtSignal(str)
    refresh_avatars_requested = pyqtSignal()
    clear_history_requested = pyqtSignal()

    def __init__(self, config: ConfigManager, palette: dict, parent=None):
        super().__init__(parent)
        self.config = config
        self.setWindowTitle("Personalizar Inicio — Niki")
        self.setModal(True)

        _content = QWidget()
        layout = QVBoxLayout(_content)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(12)

        title = QLabel("Personaliza tu Inicio")
        title.setStyleSheet("font-size: 19px; font-weight: 700;")
        layout.addWidget(title)

        sub = QLabel("Adapta el saludo, la paleta y qué módulos ves cada vez que abres Niki.")
        sub.setWordWrap(True)
        sub.setStyleSheet(f"font-size: 12px; color: {palette['on_surface_variant']};")
        layout.addWidget(sub)

        layout.addWidget(QLabel("Tu nombre para el saludo"))
        self.name_input = QLineEdit(str(config.data.get("user_name") or ""))
        self.name_input.setProperty("class", "M3Input")
        self.name_input.setPlaceholderText("Ej. Alex, María, Niki...")
        self.name_input.setMaxLength(32)
        layout.addWidget(self.name_input)

        layout.addWidget(QLabel("Tema y color dinámico"))
        theme_row = QHBoxLayout()
        light_btn = QPushButton("  Claro")
        light_btn.setProperty("class", "FilterChip")
        light_btn.setCheckable(True)
        light_btn.setChecked(config.data["theme"] == "light")
        light_btn.setIcon(make_icon("sun", palette["on_surface"], 16))
        light_btn.clicked.connect(lambda: self.theme_changed.emit("light"))

        dark_btn = QPushButton("  Oscuro")
        dark_btn.setProperty("class", "FilterChip")
        dark_btn.setCheckable(True)
        dark_btn.setChecked(config.data["theme"] == "dark")
        dark_btn.setIcon(make_icon("moon", palette["on_surface"], 16))
        dark_btn.clicked.connect(lambda: self.theme_changed.emit("dark"))

        tg = QButtonGroup(self)
        tg.addButton(light_btn)
        tg.addButton(dark_btn)
        theme_row.addWidget(light_btn)
        theme_row.addWidget(dark_btn)
        layout.addLayout(theme_row)

        accent_grid = QGridLayout()
        accent_grid.setSpacing(8)
        for idx, (key, info) in enumerate(ACCENT_PRESETS.items()):
            ab = QPushButton(info["label"])
            ab.setCursor(Qt.CursorShape.PointingHandCursor)
            sel = config.data["accent"] == key
            if key == "blackpink":
                border = "2px solid #FF98C9" if sel else "1px solid #FF4FA3"
                ab.setStyleSheet(
                    f"background-color: #000000; color: #FF6EB4; border: {border}; "
                    "border-radius: 14px; padding: 8px 10px; font-size: 11px; font-weight: 800; letter-spacing: 0.6px;"
                )
            else:
                border = f"2px solid {palette['on_surface']}" if sel else "1px solid transparent"
                ab.setStyleSheet(
                    f"background-color: {info['swatch']}; color: white; border: {border}; "
                    "border-radius: 14px; padding: 8px 10px; font-size: 11px; font-weight: 700;"
                )
            ab.clicked.connect(lambda _, k=key: self.accent_changed.emit(k))
            accent_grid.addWidget(ab, idx // 3, idx % 3)
        layout.addLayout(accent_grid)

        layout.addWidget(QLabel("Widgets visibles en Inicio"))
        current_widgets = dict(DEFAULT_HOME_WIDGETS)
        current_widgets.update(config.data.get("home_widgets") or {})
        self._checks: dict[str, QCheckBox] = {}
        labels = [
            ("top_artist", "Tarjeta destacada de Artista / Canal #1"),
            ("mixes", "Mixes y Remixes personalizados"),
            ("badges", "Insignias de oyente y logros (estilo YouTube Music)"),
            ("stats", "Resumen de estadísticas personales"),
            ("dna", "Tu ADN musical (plataformas y ritmo horario)"),
            ("top_artists", "Estantería de Artistas y canales más vistos"),
            ("subscriptions", "Tus canales suscritos"),
            ("recent", "Estantería de Recientes"),
            ("history_feed", "Historial rápido en línea de tiempo"),
            ("favorites", "Estantería de Favoritos"),
            ("genres", "Explorar por género y botón Sorpréndeme"),
            ("sources", "Directorio de fuentes"),
        ]
        for wkey, wlabel in labels:
            chk = QCheckBox(wlabel)
            chk.setChecked(bool(current_widgets.get(wkey, True)))
            chk.setCursor(Qt.CursorShape.PointingHandCursor)
            chk.setStyleSheet(f"color: {palette['on_surface']}; font-size: 12px; padding: 2px 0px;")
            layout.addWidget(chk)
            self._checks[wkey] = chk

        tools_row = QHBoxLayout()
        tools_row.setSpacing(8)
        refresh_btn = QPushButton("  Actualizar fotos de artistas")
        refresh_btn.setProperty("class", "TonalBtn")
        refresh_btn.setIcon(make_icon("sparkle", palette["on_primary_container"], 15))
        refresh_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        refresh_btn.clicked.connect(self.refresh_avatars_requested.emit)
        tools_row.addWidget(refresh_btn)

        clear_hist_btn = QPushButton("  Limpiar historial")
        clear_hist_btn.setProperty("class", "OutlineBtn")
        clear_hist_btn.setIcon(make_icon("trash", palette["danger"], 15))
        clear_hist_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        clear_hist_btn.clicked.connect(self._on_clear_history)
        tools_row.addWidget(clear_hist_btn)
        layout.addLayout(tools_row)

        btns = QHBoxLayout()
        btns.addStretch()
        cancel_btn = QPushButton("Cancelar")
        cancel_btn.setProperty("class", "OutlineBtn")
        cancel_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        cancel_btn.clicked.connect(self.reject)
        save_btn = QPushButton("Guardar cambios")
        save_btn.setProperty("class", "FilledBtn")
        save_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        save_btn.clicked.connect(self._save)
        btns.addWidget(cancel_btn)
        btns.addWidget(save_btn)
        layout.addLayout(btns)
        _make_dialog_responsive(self, _content, preferred_w=520, preferred_h=620, parent=parent)

    def _on_clear_history(self):
        reply = QMessageBox.question(
            self,
            "Limpiar historial",
            "¿Eliminar todo el historial de reproducción de Inicio?",
        )
        if reply == QMessageBox.StandardButton.Yes:
            self.clear_history_requested.emit()

    def _save(self):
        name = self.name_input.text().strip()[:32]
        widgets = {k: bool(chk.isChecked()) for k, chk in self._checks.items()}
        self.settings_changed.emit(name, widgets)
        self.accept()


class HomeSourceCard(QFrame):
    """Píldora glass compacta y elegante para acceder a cada plataforma."""
    clicked = pyqtSignal(str)

    def __init__(self, source: dict, palette: dict, is_add_card: bool = False, parent=None):
        super().__init__(parent)
        self.source = source
        self.is_add_card = is_add_card
        self._palette = palette
        self._hovered = False
        self._accent = QColor(palette["primary"] if is_add_card else str(source.get("color") or palette["primary"]))
        self.setObjectName("HomeSourceCard")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setFixedHeight(54)

        lay = QHBoxLayout(self)
        lay.setContentsMargins(10, 7, 14, 7)
        lay.setSpacing(11)

        self.badge = QLabel()
        self.badge.setFixedSize(36, 36)
        self.badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(self.badge)

        col = QVBoxLayout()
        col.setSpacing(0)
        col.addStretch(1)
        name = "Añadir fuente JSON" if is_add_card else str(source.get("full_name") or source.get("name") or "Plataforma")
        self.title_lbl = QLabel(name)
        desc = "API o local" if is_add_card else str(source.get("category") or "Multimedia")
        self.sub_lbl = QLabel(desc)
        col.addWidget(self.title_lbl)
        col.addWidget(self.sub_lbl)
        col.addStretch(1)
        lay.addLayout(col, 1)

        self.dot_lbl = QLabel("↗" if not is_add_card else "+")
        lay.addWidget(self.dot_lbl)

        self.update_theme(palette)

    def enterEvent(self, event):
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        path = QPainterPath()
        path.addRoundedRect(rect, 16.0, 16.0)

        dark = _is_dark_palette(self._palette)
        base_hex = "#0B0B0F" if (dark and str(self._palette.get("surface")).lower() == "#000000") else self._palette["surface_container"]
        bg = QColor(self._palette["surface_container_high"] if self._hovered else base_hex)
        painter.fillPath(path, bg)

        glow = QRadialGradient(28.0, rect.height() * 0.5, rect.width() * 0.52)
        gc = QColor(self._accent)
        gc.setAlpha(68 if self._hovered else (26 if dark else 16))
        glow.setColorAt(0.0, gc)
        glow.setColorAt(1.0, QColor(0, 0, 0, 0))
        painter.save()
        painter.setClipPath(path)
        painter.fillRect(rect, glow)
        painter.restore()

        if self._hovered:
            rim = QColor(self._accent)
            rim.setAlpha(150)
        else:
            rim = QColor(255, 255, 255, 16) if dark else QColor(0, 0, 0, 12)
        painter.setPen(QPen(rim, 1.0))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawPath(path)
        painter.end()

    def update_theme(self, palette: dict):
        self._palette = palette
        if self.is_add_card:
            ac = QColor(palette["primary"])
            icon_name = "add"
            icon_hex = palette["primary"]
        else:
            icon_hex = str(self.source.get("color") or palette["primary"])
            ac = QColor(icon_hex)
            icon_name = str(self.source.get("icon") or "globe")
        self._accent = ac
        bg_alpha = 52 if _is_dark_palette(palette) else 34
        self.badge.setStyleSheet(
            f"background-color: rgba({ac.red()}, {ac.green()}, {ac.blue()}, {bg_alpha}); border-radius: 11px;"
        )
        self.badge.setPixmap(render_svg_pixmap(icon_name, icon_hex, 17))
        self.title_lbl.setStyleSheet(f"font-size: 12.5px; font-weight: 700; color: {palette['on_surface']};")
        self.sub_lbl.setStyleSheet(f"font-size: 9.5px; font-weight: 500; color: {palette['on_surface_variant']};")
        self.dot_lbl.setStyleSheet(f"font-size: 13px; font-weight: 700; color: {icon_hex};")
        self.update()

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            sid = "__add__" if self.is_add_card else str(self.source.get("id") or "")
            self.clicked.emit(sid)
        super().mouseReleaseEvent(event)


class HomeGenrePill(QPushButton):
    """Tile editorial oscuro con resplandor joya y medallón vectorial."""
    genre_clicked = pyqtSignal(dict)

    def __init__(self, genre: dict, parent=None):
        super().__init__(parent)
        self.genre = genre
        self._title = str(genre.get("title") or "")
        self._hovered = False
        self._c1, self._c2, self._icon_name = _HOME_GENRE_STYLES.get(
            self._title, ("#94A3B8", "#334155", "music_note")
        )
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setFixedHeight(58)
        self.setText("")
        self.setToolTip(f"Explorar {self._title}")
        self.clicked.connect(lambda: self.genre_clicked.emit(self.genre))

    def enterEvent(self, event):
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        path = QPainterPath()
        path.addRoundedRect(rect, 15.0, 15.0)

        c1 = QColor(self._c1)
        c2 = QColor(self._c2)
        base = QLinearGradient(0.0, 0.0, rect.width(), rect.height())
        base.setColorAt(0.0, QColor("#111118"))
        base.setColorAt(1.0, QColor("#09090D"))
        painter.fillPath(path, base)

        tint = QRadialGradient(rect.width() * 0.85, rect.height() * 0.5, rect.width() * 0.85)
        tc = QColor(c1)
        tc.setAlpha(115 if self._hovered else 72)
        tc2 = QColor(c2)
        tc2.setAlpha(60 if self._hovered else 28)
        tint.setColorAt(0.0, tc)
        tint.setColorAt(0.55, tc2)
        tint.setColorAt(1.0, QColor(0, 0, 0, 0))

        painter.save()
        painter.setClipPath(path)
        painter.fillRect(rect, tint)
        deco_pm = render_svg_pixmap(self._icon_name, c1.lighter(120).name(), 22)
        painter.setOpacity(0.95 if self._hovered else 0.72)
        painter.drawPixmap(int(rect.width() - 34), int(rect.height() * 0.5 - 11), deco_pm)
        painter.restore()

        rim = QColor(c1)
        rim.setAlpha(175 if self._hovered else 54)
        painter.setPen(QPen(rim, 1.0))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawPath(path)

        f = QFont(painter.font())
        f.setPointSize(9)
        f.setBold(True)
        painter.setFont(f)
        painter.setPen(QColor("#FFFFFF"))
        elided = QFontMetrics(f).elidedText(self._title, Qt.TextElideMode.ElideRight, max(40, int(rect.width() - 44)))
        painter.drawText(QRectF(14.0, 0.0, rect.width() - 44.0, rect.height()), Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, elided)
        painter.end()


class _CleanMediaThumb(QWidget):
    """Portada limpia 16:9 con desenfoque ambiental automático, duración y botón Play al pasar el ratón."""
    clicked = pyqtSignal()

    def __init__(self, duration_text: str, icon_name: str, accent_hex: str, palette: dict, parent=None):
        super().__init__(parent)
        self._duration_text = (duration_text or "").strip()
        self._icon_name = icon_name
        self._accent_hex = accent_hex
        self._palette = palette
        self._pm: QPixmap | None = None
        self._cached_pm: QPixmap | None = None
        self._cached_key: tuple[int, int, int, int] = (0, 0, 0, 0)
        self._hovered = False
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setFixedHeight(132)

    def set_pixmap(self, pm: QPixmap):
        if pm is not None and not pm.isNull():
            self._pm = pm
            self._cached_pm = None
            self._cached_key = (0, 0, 0, 0)
            self.update()

    def update_theme(self, palette: dict):
        self._palette = palette
        self._cached_pm = None
        self._cached_key = (0, 0, 0, 0)
        self.update()

    def enterEvent(self, event):
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
        super().mouseReleaseEvent(event)

    def paintEvent(self, _event):
        painter = QPainter(self)
        w, h = self.width(), self.height()
        rect = QRectF(0.0, 0.0, float(w), float(h))
        bg = QColor(self._palette["surface_container_high"])
        if self._pm is not None and w >= 2 and h >= 2:
            key = (w, h, int(self._pm.cacheKey()), int(bg.rgba()))
            if self._cached_pm is None or self._cached_key != key:
                buf = QPixmap(w, h)
                buf.fill(Qt.GlobalColor.transparent)
                bp = QPainter(buf)
                bp.setRenderHint(QPainter.RenderHint.Antialiasing, True)
                bp.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
                _paint_ambient_cover(bp, rect, self._pm, radius=14.0, fallback_bg=bg)
                bp.end()
                self._cached_pm = buf
                self._cached_key = key
            painter.drawPixmap(0, 0, self._cached_pm)
        else:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            clip = QPainterPath()
            clip.addRoundedRect(rect, 14.0, 14.0)
            painter.fillPath(clip, bg)
            ic = render_svg_pixmap(self._icon_name, self._accent_hex, 30)
            painter.drawPixmap(int((rect.width() - 30) * 0.5), int((rect.height() - 30) * 0.5), ic)

        if self._hovered:
            clip = QPainterPath()
            clip.addRoundedRect(rect, 14.0, 14.0)
            painter.save()
            painter.setClipPath(clip)
            painter.fillRect(rect, QColor(0, 0, 0, 74))
            btn_r = QRectF(rect.center().x() - 21.0, rect.center().y() - 21.0, 42.0, 42.0)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(255, 255, 255, 236))
            painter.drawEllipse(btn_r)
            p_ic = render_svg_pixmap("play", "#0F1116", 20)
            painter.drawPixmap(int(btn_r.x() + 12), int(btn_r.y() + 11), p_ic)
            painter.restore()

        if self._duration_text:
            f = QFont(painter.font())
            f.setPointSize(8)
            f.setBold(True)
            painter.setFont(f)
            fm = QFontMetrics(f)
            pw = fm.horizontalAdvance(self._duration_text) + 12.0
            ph = fm.height() + 5.0
            pr = QRectF(rect.width() - pw - 8.0, rect.height() - ph - 8.0, pw, ph)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(0, 0, 0, 188))
            painter.drawRoundedRect(pr, 6.0, 6.0)
            painter.setPen(QColor("#FFFFFF"))
            painter.drawText(pr, Qt.AlignmentFlag.AlignCenter, self._duration_text)
        painter.end()


class HomeMiniMediaCard(QFrame):
    """Tarjeta editorial limpia sin logotipos intrusivos sobre las portadas."""
    play_requested = pyqtSignal(dict)

    THUMB_W = 640
    THUMB_H = 360

    def __init__(self, item: dict, palette: dict, parent=None):
        super().__init__(parent)
        self.item = item
        self._palette = palette
        self.thumb_url = str(item.get("thumbnail") or "").strip()
        self.setObjectName("HomeMiniCard")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(8, 8, 8, 10)
        lay.setSpacing(8)

        icon_name = "music_note" if item.get("kind") == "music" else "play"
        pcolor = str(item.get("platform_color") or palette["primary"])
        self.thumb_widget = _CleanMediaThumb(
            duration_text=str(item.get("duration_text") or ""),
            icon_name=icon_name,
            accent_hex=pcolor,
            palette=palette,
            parent=self,
        )
        self.thumb_widget.clicked.connect(lambda: self.play_requested.emit(self.item))
        lay.addWidget(self.thumb_widget)

        title = str(item.get("title") or "Sin título")
        self.title_lbl = QLabel(title if len(title) <= 52 else title[:49] + "…")
        self.title_lbl.setWordWrap(True)
        self.title_lbl.setFixedHeight(35)
        self.title_lbl.setToolTip(title)
        lay.addWidget(self.title_lbl)

        self.sub_lbl = QLabel()
        self.sub_lbl.setTextFormat(Qt.TextFormat.RichText)
        lay.addWidget(self.sub_lbl)

        self.update_theme(palette)

    def _refresh_sub(self):
        import html as _html

        pcolor = str(self.item.get("platform_color") or self._palette["primary"])
        artist = str(self.item.get("artist") or "").strip()
        pname = str(self.item.get("platform_name") or "").strip()
        if artist and pname:
            short_a = artist if len(artist) <= 24 else artist[:21] + "…"
            self.sub_lbl.setText(f"{_html.escape(short_a)}  ·  <span style='color:{pcolor};'>●</span> {_html.escape(pname)}")
        elif artist:
            self.sub_lbl.setText(_html.escape(artist))
        elif pname:
            self.sub_lbl.setText(f"<span style='color:{pcolor};'>●</span> {_html.escape(pname)}")
        else:
            self.sub_lbl.setText("")

    def _sync_thumb_height(self):
        w = max(0, self.width() - 16)
        if w < 60:
            return
        target_h = max(112, min(250, int(round(w * 9.0 / 16.0))))
        if abs(self.thumb_widget.height() - target_h) >= 8:
            self.thumb_widget.setFixedHeight(target_h)
            self.updateGeometry()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._sync_thumb_height()

    def showEvent(self, event):
        super().showEvent(event)
        self._sync_thumb_height()

    def set_thumbnail_pixmap(self, pm: QPixmap):
        self.thumb_widget.set_pixmap(pm)

    def update_theme(self, palette: dict):
        self._palette = palette
        self.thumb_widget.update_theme(palette)
        self.title_lbl.setStyleSheet(f"font-size: 12.5px; font-weight: 700; color: {palette['on_surface']};")
        self.sub_lbl.setStyleSheet(f"font-size: 11px; color: {palette['on_surface_variant']};")
        self._refresh_sub()

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.play_requested.emit(self.item)
        super().mouseReleaseEvent(event)


class ChannelHeroFetchThread(QThread):
    """Obtiene en segundo plano el perfil completo (banner, avatar, suscriptores, descripción) de un canal."""
    profile_ready = pyqtSignal(str, dict)

    def __init__(self, channel_url: str, force_refresh: bool = False, parent=None):
        super().__init__(parent)
        self.channel_url = str(channel_url or "").strip()
        self.force_refresh = bool(force_refresh)

    def run(self):
        if self.isInterruptionRequested() or not self.channel_url:
            return
        if "youtube.com" not in self.channel_url.lower():
            return
        try:
            prof = get_channel_profile(self.channel_url, force_refresh=self.force_refresh)
        except Exception:
            prof = None
        if not self.isInterruptionRequested() and isinstance(prof, dict) and prof:
            self.profile_ready.emit(self.channel_url, prof)


class _ChannelBannerArt(QWidget):
    """Banner widescreen estilo YouTube con degradado ambiental y botón flotante Volver."""
    back_clicked = pyqtSignal()

    def __init__(self, palette: dict, parent=None):
        super().__init__(parent)
        self._palette = palette
        self._pm: QPixmap | None = None
        self._ambient_color = QColor(palette["primary"])
        self._channel_name = ""
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setFixedHeight(192)

        self.back_btn = QToolButton(self)
        self.back_btn.setToolTip("Volver")
        self.back_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.back_btn.setFixedSize(38, 38)
        self.back_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.back_btn.clicked.connect(self.back_clicked.emit)
        self.back_btn.move(14, 14)

        self.update_theme(palette)

    def set_banner(self, pm: QPixmap | None):
        self._pm = pm if (pm is not None and not pm.isNull()) else None
        if self._pm is not None:
            self._ambient_color = _extract_dominant_color(self._pm, self._palette["primary"])
        self.update()

    def set_ambient_color(self, color: QColor | str):
        self._ambient_color = QColor(color) if isinstance(color, str) else QColor(color)
        self.update()

    def set_channel_name(self, name: str):
        self._channel_name = str(name or "").strip()
        self.update()

    def update_theme(self, palette: dict):
        self._palette = palette
        self.back_btn.setIcon(make_icon("arrow_back", "#FFFFFF", 18))
        self.back_btn.setStyleSheet(
            "QToolButton { background-color: rgba(14, 16, 22, 168); "
            "border: 1px solid rgba(255, 255, 255, 48); border-radius: 19px; }"
            "QToolButton:hover { background-color: rgba(30, 34, 44, 224); "
            "border: 1px solid rgba(255, 255, 255, 92); }"
        )
        self.back_btn.raise_()
        self.update()

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

        rect = QRectF(self.rect())
        w, h = rect.width(), rect.height()
        if w < 10 or h < 10:
            painter.end()
            return

        clip = QPainterPath()
        clip.addRoundedRect(rect, 22.0, 22.0)
        painter.setClipPath(clip)

        if self._pm is not None and not self._pm.isNull():
            pw, ph = float(self._pm.width()), float(self._pm.height())
            scale = max(w / max(1.0, pw), h / max(1.0, ph))
            dw, dh = pw * scale, ph * scale
            dx = (w - dw) * 0.5
            dy = (h - dh) * 0.5
            painter.drawPixmap(QRectF(dx, dy, dw, dh), self._pm, QRectF(0.0, 0.0, pw, ph))

            scrim = QLinearGradient(0.0, 0.0, 0.0, h)
            scrim.setColorAt(0.0, QColor(0, 0, 0, 56))
            scrim.setColorAt(0.55, QColor(0, 0, 0, 10))
            scrim.setColorAt(1.0, QColor(0, 0, 0, 110))
            painter.fillRect(rect, scrim)
        else:
            dark = _is_dark_palette(self._palette)
            c1 = QColor(self._ambient_color)
            c2 = QColor(self._palette["surface_container_high"])
            grad = QLinearGradient(0.0, 0.0, w, h)
            c1.setAlpha(190 if dark else 145)
            grad.setColorAt(0.0, c1)
            grad.setColorAt(0.55, c1.darker(150))
            grad.setColorAt(1.0, c2)
            painter.fillRect(rect, QColor(self._palette["surface_container"]))
            painter.fillRect(rect, grad)

            orb = QRadialGradient(w * 0.78, h * 0.30, w * 0.42)
            oc = QColor(self._ambient_color).lighter(135)
            oc.setAlpha(95)
            orb.setColorAt(0.0, oc)
            orb.setColorAt(1.0, QColor(0, 0, 0, 0))
            painter.fillRect(rect, orb)

            if self._channel_name:
                f = QFont(painter.font())
                f.setPointSize(28)
                f.setBold(True)
                painter.setFont(f)
                wm_c = QColor(255, 255, 255, 26)
                painter.setPen(wm_c)
                painter.drawText(
                    rect.adjusted(28.0, 0.0, -28.0, 0.0),
                    Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                    self._channel_name[:22],
                )

        rim = QColor(255, 255, 255, 26) if _is_dark_palette(self._palette) else QColor(0, 0, 0, 16)
        painter.setPen(QPen(rim, 1.0))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(rect.adjusted(0.5, 0.5, -0.5, -0.5), 22.0, 22.0)
        painter.end()


_BANNERS_HD_DIR = _NIKI_CONFIG_DIR / "banners_hd"


def _upgrade_yt_banner_url(url: str, target_w: int = 2560) -> str:
    clean = str(url or "").strip()
    if not clean:
        return ""
    low = clean.lower()
    if "googleusercontent.com" not in low and "ggpht.com" not in low:
        return clean
    if re.search(r"=w(\d+)-h(\d+)", clean):
        def _scale_wh(m):
            w = max(1, int(m.group(1)))
            h = max(1, int(m.group(2)))
            if w >= target_w:
                return m.group(0)
            nh = max(1, int(round(h * (target_w / float(w)))))
            return f"=w{target_w}-h{nh}"
        return re.sub(r"=w(\d+)-h(\d+)", _scale_wh, clean, count=1)
    if re.search(r"=w\d+-", clean):
        return re.sub(r"=w\d+-", f"=w{target_w}-", clean, count=1)
    if re.search(r"=w\d+$", clean):
        return re.sub(r"=w\d+$", f"=w{target_w}", clean, count=1)
    if re.search(r"=s\d+", clean):
        return re.sub(r"=s\d+[^\"'&\s]*", f"=w{target_w}-fcrop64=1,00005a57ffffa5a8-k-c0xffffffff-no-nd-rj", clean, count=1)
    return clean


class BannerHiResThread(QThread):
    """Descarga y cachea el banner original en alta resolución (hasta 2560px) sin recorte a 544px."""
    banner_ready = pyqtSignal(str, bytes)

    def __init__(self, raw_url: str, parent=None):
        super().__init__(parent)
        self.raw_url = str(raw_url or "").strip()

    def run(self):
        if self.isInterruptionRequested() or not self.raw_url.startswith(("http://", "https://")):
            return
        try:
            _BANNERS_HD_DIR.mkdir(parents=True, exist_ok=True)
            hd_url = _upgrade_yt_banner_url(self.raw_url, 2560)
            digest = hashlib.sha1(hd_url.encode("utf-8")).hexdigest()
            cache_file = _BANNERS_HD_DIR / f"{digest}.img"
            if cache_file.is_file() and cache_file.stat().st_size > 2048:
                data = cache_file.read_bytes()
                if not self.isInterruptionRequested() and data:
                    self.banner_ready.emit(self.raw_url, data)
                return

            candidates = [hd_url]
            if self.raw_url != hd_url:
                candidates.append(self.raw_url)
            for cand in candidates:
                if self.isInterruptionRequested():
                    return
                try:
                    req = urllib.request.Request(cand, headers={"User-Agent": HTTP_UA})
                    with urllib.request.urlopen(req, timeout=10, context=get_ssl_context()) as resp:
                        blob = resp.read(12 * 1024 * 1024)
                    if blob and len(blob) >= 2048:
                        tmp = cache_file.with_suffix(".tmp")
                        tmp.write_bytes(blob)
                        os.replace(tmp, cache_file)
                        if not self.isInterruptionRequested():
                            self.banner_ready.emit(self.raw_url, blob)
                        return
                except Exception:
                    continue
        except Exception:
            pass


class ChannelHeroHeader(QWidget):
    """Encabezado de canal con identidad Niki: banner HD + avatar circular 50% encima y 50% fuera."""
    back_clicked = pyqtSignal()
    subscribe_clicked = pyqtSignal()
    open_external_clicked = pyqtSignal()

    def __init__(self, palette: dict, parent=None):
        super().__init__(parent)
        self._palette = palette
        self._profile: dict = {}
        self._videos_count = 0
        self._has_more = False
        self._subscribed = False
        self._avatar_size = 116
        self.avatar_url = ""
        self.banner_url = ""

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 6)
        root.setSpacing(0)

        self.banner_view = _ChannelBannerArt(palette, self)
        self.banner_view.back_clicked.connect(self.back_clicked.emit)
        root.addWidget(self.banner_view)

        self.info_widget = QWidget(self)
        info_row = QHBoxLayout(self.info_widget)
        info_row.setContentsMargins(self._avatar_size + 46, 12, 10, 12)
        info_row.setSpacing(18)
        self._info_row = info_row

        text_col = QVBoxLayout()
        text_col.setSpacing(3)

        self.name_lbl = QLabel("Canal")
        self.name_lbl.setWordWrap(True)
        text_col.addWidget(self.name_lbl)

        self.meta_lbl = QLabel("")
        self.meta_lbl.setWordWrap(True)
        text_col.addWidget(self.meta_lbl)

        self.desc_lbl = QLabel("")
        self.desc_lbl.setWordWrap(True)
        self.desc_lbl.setMaximumHeight(34)
        text_col.addWidget(self.desc_lbl)
        text_col.addStretch(1)
        info_row.addLayout(text_col, 1)

        actions_col = QHBoxLayout()
        actions_col.setSpacing(8)

        self.sub_btn = QPushButton("Suscribirse")
        self.sub_btn.setObjectName("ChannelSubBtn")
        self.sub_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.sub_btn.setMinimumHeight(38)
        self.sub_btn.clicked.connect(self.subscribe_clicked.emit)
        actions_col.addWidget(self.sub_btn, 0, Qt.AlignmentFlag.AlignTop)

        self.ext_btn = QToolButton()
        self.ext_btn.setProperty("class", "IconBtn")
        self.ext_btn.setToolTip("Abrir canal en el navegador")
        self.ext_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.ext_btn.clicked.connect(self.open_external_clicked.emit)
        actions_col.addWidget(self.ext_btn, 0, Qt.AlignmentFlag.AlignTop)

        info_row.addLayout(actions_col, 0)
        self.info_widget.setMinimumHeight((self._avatar_size // 2) + 28)
        root.addWidget(self.info_widget)

        self.divider = QFrame()
        self.divider.setFixedHeight(1)
        root.addWidget(self.divider)

        # Avatar superpuesto directamente como hijo de ChannelHeroHeader (50% en banner, 50% fuera)
        self.avatar_widget = HomeRingAvatarWidget(
            size=self._avatar_size,
            ring_width=3.5,
            cutout_width=5.5,
            parent=self,
        )
        self.avatar_widget.raise_()

        self.update_theme(palette)
        self._layout_overlapping_avatar()

    def _layout_overlapping_avatar(self):
        bn_h = self.banner_view.height()
        ax = 26
        ay = max(0, bn_h - (self._avatar_size // 2))
        self.avatar_widget.move(ax, ay)
        self.avatar_widget.raise_()
        self._info_row.setContentsMargins(ax + self._avatar_size + 20, 12, 10, 12)
        self.info_widget.setMinimumHeight((self._avatar_size // 2) + 34)

    def adapt_width(self, window_width: int):
        if window_width < 760:
            self.banner_view.setFixedHeight(132)
            self._avatar_size = 88
        elif window_width < 1040:
            self.banner_view.setFixedHeight(168)
            self._avatar_size = 104
        elif window_width >= 1800:
            self.banner_view.setFixedHeight(252)
            self._avatar_size = 132
        else:
            self.banner_view.setFixedHeight(208)
            self._avatar_size = 118
        self.avatar_widget.set_avatar_size(self._avatar_size)
        self._layout_overlapping_avatar()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._layout_overlapping_avatar()

    def showEvent(self, event):
        super().showEvent(event)
        self._layout_overlapping_avatar()

    def set_profile(
        self,
        profile: dict,
        videos_count: int = 0,
        has_more: bool = False,
        subscribed: bool = False,
        avatar_pm: QPixmap | None = None,
        banner_pm: QPixmap | None = None,
    ):
        self._profile = dict(profile or {})
        self._videos_count = max(0, int(videos_count or 0))
        self._has_more = bool(has_more)
        self._subscribed = bool(subscribed)

        name = str(self._profile.get("name") or "Canal").strip()
        handle = str(self._profile.get("handle") or "").strip()
        subs_txt = str(self._profile.get("subscribers_text") or "").strip()
        desc = " ".join(str(self._profile.get("description") or "").split())

        self.name_lbl.setText(name)
        self.banner_view.set_channel_name(name)

        meta_parts: list[str] = []
        if handle:
            meta_parts.append(handle)
        if subs_txt:
            meta_parts.append(subs_txt)
        if self._videos_count > 0:
            v_txt = f"{self._videos_count} videos"
            if self._has_more:
                v_txt += " cargados"
            meta_parts.append(v_txt)
        else:
            meta_parts.append("Cargando videos...")
        self.meta_lbl.setText("   ·   ".join(meta_parts))

        if desc:
            self.desc_lbl.setText(desc if len(desc) <= 155 else desc[:152] + "…")
            self.desc_lbl.setToolTip(str(self._profile.get("description") or ""))
            self.desc_lbl.show()
        else:
            self.desc_lbl.hide()

        self.avatar_url = str(self._profile.get("avatar") or "").strip()
        self.banner_url = str(self._profile.get("banner") or "").strip()

        if avatar_pm is not None and not avatar_pm.isNull():
            self.set_avatar_pixmap(avatar_pm)
        else:
            self.avatar_widget.set_avatar(None, name)

        if banner_pm is not None and not banner_pm.isNull():
            self.set_banner_pixmap(banner_pm)
        else:
            self.banner_view.set_banner(None)

        self.set_subscribed(subscribed)
        self._layout_overlapping_avatar()

    def set_videos_count(self, count: int, has_more: bool = False):
        self._videos_count = max(0, int(count or 0))
        self._has_more = bool(has_more)
        handle = str(self._profile.get("handle") or "").strip()
        subs_txt = str(self._profile.get("subscribers_text") or "").strip()
        meta_parts: list[str] = []
        if handle:
            meta_parts.append(handle)
        if subs_txt:
            meta_parts.append(subs_txt)
        if self._videos_count > 0:
            v_txt = f"{self._videos_count} videos"
            if self._has_more:
                v_txt += " cargados"
            meta_parts.append(v_txt)
        self.meta_lbl.setText("   ·   ".join(meta_parts))

    def set_subscribed(self, subscribed: bool):
        self._subscribed = bool(subscribed)
        self.sub_btn.setText("Suscrito" if self._subscribed else "Suscribirse")
        self.sub_btn.setProperty("subscribed", "true" if self._subscribed else "false")
        self.sub_btn.style().unpolish(self.sub_btn)
        self.sub_btn.style().polish(self.sub_btn)

    def set_avatar_pixmap(self, pm: QPixmap):
        if pm is None or pm.isNull():
            return
        dom = _extract_dominant_color(pm, self._palette["primary"])
        self.avatar_widget.set_accent(dom)
        self.avatar_widget.set_avatar(pm, str(self._profile.get("name") or "C"))
        if not self.banner_view._pm:
            self.banner_view.set_ambient_color(dom)

    def set_banner_pixmap(self, pm: QPixmap):
        if pm is None or pm.isNull():
            return
        self.banner_view.set_banner(pm)

    def update_theme(self, palette: dict):
        self._palette = palette
        self.banner_view.update_theme(palette)
        self.avatar_widget.set_bg(palette["surface_container_high"])
        self.avatar_widget.set_cutout_color(palette["surface"], width=5.5)
        self.name_lbl.setStyleSheet(
            f"font-size: 28px; font-weight: 800; letter-spacing: -0.4px; color: {palette['on_surface']};"
        )
        self.meta_lbl.setStyleSheet(
            f"font-size: 13px; font-weight: 500; color: {palette['on_surface_variant']};"
        )
        self.desc_lbl.setStyleSheet(
            f"font-size: 12px; color: {palette['on_surface_variant']};"
        )
        self.ext_btn.setIcon(make_icon("open_external", palette["on_surface_variant"], 18))
        div_col = "rgba(255, 255, 255, 18)" if _is_dark_palette(palette) else "rgba(0, 0, 0, 14)"
        self.divider.setStyleSheet(f"background-color: {div_col}; border: none;")


class _PipOverlayControls(QWidget):
    """Overlay flotante sin bordes sobre el video PiP (soporta modo nativo interno y modo desacoplado sobre otras apps)."""
    RESIZE_MARGIN = 10

    def __init__(self, pip_win: "FloatingPipWindow", palette: dict):
        super().__init__(
            pip_win,
            Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint,
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setMouseTracking(True)

        self._pip = pip_win
        self._palette = palette
        self._controls_visible = False
        self._radius = 14.0
        self._dragging = False
        self._drag_offset = QPoint(0, 0)
        self._resize_edges = ""
        self._resize_start_geo = QRect()
        self._resize_start_pos = QPoint(0, 0)
        self._playing = False
        self._muted = False
        self._pinned = True
        self._docked = True
        self._quality_text = ""

        root = QVBoxLayout(self)
        root.setContentsMargins(10, 8, 10, 8)
        root.setSpacing(0)

        # ---- Controles superiores (Badge modo/Eco + Acoplar/Desacoplar, Pin, Expandir, Cerrar) ----
        self.top_row_w = QWidget(self)
        self.top_row_w.setMouseTracking(True)
        top_lay = QHBoxLayout(self.top_row_w)
        top_lay.setContentsMargins(0, 0, 0, 0)
        top_lay.setSpacing(4)

        self.mode_badge_lbl = QLabel("En Niki")
        top_lay.addWidget(self.mode_badge_lbl, 0, Qt.AlignmentFlag.AlignVCenter)
        top_lay.addStretch(1)

        self.dock_btn = self._mk_btn("Desacoplar sobre otras apps", 28)
        self.dock_btn.clicked.connect(self._pip.toggle_dock_mode)
        self.pin_btn = self._mk_btn("Fijar siempre encima (activo)", 28)
        self.pin_btn.clicked.connect(self._pip.toggle_pin)
        self.expand_btn = self._mk_btn("Volver al reproductor", 28)
        self.expand_btn.clicked.connect(self._pip.expand_requested.emit)
        self.close_btn = self._mk_btn("Cerrar mini-reproductor", 28)
        self.close_btn.clicked.connect(self._pip.close_requested.emit)
        top_lay.addWidget(self.dock_btn)
        top_lay.addWidget(self.pin_btn)
        top_lay.addWidget(self.expand_btn)
        top_lay.addWidget(self.close_btn)
        root.addWidget(self.top_row_w)

        root.addStretch(1)

        # ---- Controles centrales (Prev · Play/Pausa · Next) ----
        self.center_row_w = QWidget(self)
        self.center_row_w.setMouseTracking(True)
        c_lay = QHBoxLayout(self.center_row_w)
        c_lay.setContentsMargins(0, 0, 0, 0)
        c_lay.setSpacing(12)
        c_lay.addStretch(1)
        self.prev_btn = self._mk_btn("Anterior", 34)
        self.prev_btn.clicked.connect(self._pip.prev_requested.emit)
        self.play_btn = self._mk_btn("Reproducir / Pausar", 44)
        self.play_btn.clicked.connect(self._pip.play_toggle_requested.emit)
        self.next_btn = self._mk_btn("Siguiente", 34)
        self.next_btn.clicked.connect(self._pip.next_requested.emit)
        c_lay.addWidget(self.prev_btn)
        c_lay.addWidget(self.play_btn)
        c_lay.addWidget(self.next_btn)
        c_lay.addStretch(1)
        root.addWidget(self.center_row_w)

        root.addStretch(1)

        # ---- Barra inferior (Seekbar + Tiempo + Mute) ----
        self.bot_row_w = QWidget(self)
        self.bot_row_w.setMouseTracking(True)
        b_lay = QVBoxLayout(self.bot_row_w)
        b_lay.setContentsMargins(2, 0, 2, 0)
        b_lay.setSpacing(2)

        self.seek_slider = ClickJumpSlider(Qt.Orientation.Horizontal, self.bot_row_w, edge_pad=6.0)
        self.seek_slider.setRange(0, 0)
        self.seek_slider.setFixedHeight(16)
        self.seek_slider.seek_started.connect(self._pip.seek_started.emit)
        self.seek_slider.seek_preview.connect(self._pip.seek_preview.emit)
        self.seek_slider.seek_committed.connect(self._pip.seek_committed.emit)
        self.seek_slider.seek_cancelled.connect(self._pip.seek_cancelled.emit)
        b_lay.addWidget(self.seek_slider)

        info_r = QHBoxLayout()
        info_r.setContentsMargins(2, 0, 2, 0)
        info_r.setSpacing(4)
        self.time_lbl = QLabel("0:00 / 0:00")
        info_r.addWidget(self.time_lbl)
        info_r.addStretch(1)
        self.mute_btn = self._mk_btn("Silenciar", 26)
        self.mute_btn.clicked.connect(self._pip.mute_toggle_requested.emit)
        info_r.addWidget(self.mute_btn)
        b_lay.addLayout(info_r)
        root.addWidget(self.bot_row_w)

        self._set_controls_visible(False)
        self.update_theme(palette)

    def _mk_btn(self, tooltip: str, size: int = 28) -> QToolButton:
        b = QToolButton(self)
        b.setToolTip(tooltip)
        b.setCursor(Qt.CursorShape.PointingHandCursor)
        b.setFixedSize(size, size)
        b.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        return b

    def _set_controls_visible(self, visible: bool):
        flag = bool(visible)
        changed = (flag != self._controls_visible)
        self._controls_visible = flag
        self.top_row_w.setVisible(flag)
        self.center_row_w.setVisible(flag)
        self.bot_row_w.setVisible(flag)
        if changed:
            self.update()

    def _refresh_badge(self):
        mode_txt = "En Niki" if self._docked else "Flotante"
        if self._quality_text:
            self.mode_badge_lbl.setText(f"{mode_txt} · {self._quality_text}")
        else:
            self.mode_badge_lbl.setText(mode_txt)

    def set_docked(self, docked: bool):
        self._docked = bool(docked)
        self.pin_btn.setVisible(not self._docked)
        if self._docked:
            self.dock_btn.setToolTip("Desacoplar y fijar sobre otras apps")
            self.dock_btn.setIcon(make_icon("open_external", "#FFFFFF", 14))
        else:
            self.dock_btn.setToolTip("Acoplar dentro de Niki")
            self.dock_btn.setIcon(make_icon("pip", self._palette["primary"], 14))
        self._refresh_badge()

    def set_quality_text(self, text: str):
        self._quality_text = str(text or "").strip()
        self._refresh_badge()

    def set_playing(self, playing: bool):
        self._playing = bool(playing)
        self.play_btn.setIcon(make_icon("pause" if self._playing else "play", "#FFFFFF", 22))

    def set_muted(self, muted: bool):
        self._muted = bool(muted)
        self.mute_btn.setIcon(make_icon("volume_off" if self._muted else "volume_up", "#FF8A80" if self._muted else "#FFFFFF", 16))

    def set_pinned(self, pinned: bool):
        self._pinned = bool(pinned)
        self.pin_btn.setToolTip("Fijar siempre encima (activo)" if self._pinned else "Fijar siempre encima (desactivado)")
        self.pin_btn.setIcon(make_icon("layers", self._palette["primary"] if self._pinned else "#FFFFFF", 14))

    def set_time_text(self, text: str):
        self.time_lbl.setText(text)

    def update_theme(self, palette: dict):
        self._palette = palette
        pri = palette["primary"]
        pill_css = (
            "QToolButton { background-color: rgba(14, 16, 22, 168); border: none; border-radius: 14px; }"
            "QToolButton:hover { background-color: rgba(34, 38, 48, 226); }"
        )
        for b in (self.dock_btn, self.pin_btn, self.expand_btn, self.close_btn):
            b.setStyleSheet(pill_css)
        mid_css = (
            "QToolButton { background-color: rgba(14, 16, 22, 160); border: none; border-radius: 17px; }"
            "QToolButton:hover { background-color: rgba(255, 255, 255, 68); }"
        )
        self.prev_btn.setStyleSheet(mid_css)
        self.next_btn.setStyleSheet(mid_css)
        self.play_btn.setStyleSheet(
            "QToolButton { background-color: rgba(14, 16, 22, 188); border: none; border-radius: 22px; }"
            f"QToolButton:hover {{ background-color: {pri}; }}"
        )
        self.mute_btn.setStyleSheet(
            "QToolButton { background: transparent; border: none; border-radius: 13px; }"
            "QToolButton:hover { background-color: rgba(255, 255, 255, 52); }"
        )
        self.mode_badge_lbl.setStyleSheet(
            "background-color: rgba(14, 16, 22, 178); color: #FFFFFF; "
            "border-radius: 10px; padding: 3px 8px; font-size: 9px; font-weight: 700;"
        )
        self.time_lbl.setStyleSheet("color: #FFFFFF; font-size: 10px; font-weight: 700; background: transparent;")
        self.set_docked(self._docked)
        self.set_pinned(self._pinned)
        self.expand_btn.setIcon(make_icon("fullscreen", "#FFFFFF", 15))
        self.close_btn.setIcon(make_icon("close", "#FFFFFF", 14))
        self.prev_btn.setIcon(make_icon("skip_prev", "#FFFFFF", 18))
        self.next_btn.setIcon(make_icon("skip_next", "#FFFFFF", 18))
        self.set_playing(self._playing)
        self.set_muted(self._muted)
        self.seek_slider.set_sleek_theme(
            fill_hex=pri,
            hover_hex=palette["primary_hover"],
            track_rgba=(255, 255, 255, 92),
            thumb_hex=pri,
            ring_hex="#FFFFFF",
            track_h=3.2,
            thumb_r=5.0,
            edge_pad=6.0,
        )

    def adapt_to_size(self, w: int, h: int):
        compact = w < 290 or h < 170
        self.prev_btn.setVisible(not compact)
        self.next_btn.setVisible(not compact)
        self.time_lbl.setVisible(w >= 260)
        self.mode_badge_lbl.setVisible(w >= 270)
        play_sz = 38 if compact else 44
        self.play_btn.setFixedSize(play_sz, play_sz)
        self.play_btn.setStyleSheet(
            f"QToolButton {{ background-color: rgba(14, 16, 22, 188); border: none; border-radius: {play_sz // 2}px; }}"
            f"QToolButton:hover {{ background-color: {self._palette['primary']}; }}"
        )

    def _hit_edges(self, pos: QPoint) -> str:
        m = self.RESIZE_MARGIN
        edges = ""
        if pos.x() <= m:
            edges += "l"
        elif pos.x() >= self.width() - m:
            edges += "r"
        if pos.y() <= m:
            edges += "t"
        elif pos.y() >= self.height() - m:
            edges += "b"
        return edges

    def _apply_edge_cursor(self, edges: str):
        if edges in ("tl", "br"):
            self.setCursor(Qt.CursorShape.SizeFDiagCursor)
        elif edges in ("tr", "bl"):
            self.setCursor(Qt.CursorShape.SizeBDiagCursor)
        elif edges in ("l", "r"):
            self.setCursor(Qt.CursorShape.SizeHorCursor)
        elif edges in ("t", "b"):
            self.setCursor(Qt.CursorShape.SizeVerCursor)
        else:
            self.setCursor(Qt.CursorShape.ArrowCursor)

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = QRectF(self.rect())
        clip = QPainterPath()
        clip.addRoundedRect(rect, self._radius, self._radius)
        painter.setClipPath(clip)

        # Capa mínima (alpha=1) para capturar hover/drag/resize sobre el HWND de VLC
        painter.fillRect(rect, QColor(0, 0, 0, 1))

        if self._controls_visible:
            top_grad = QLinearGradient(0.0, 0.0, 0.0, min(58.0, rect.height() * 0.35))
            top_grad.setColorAt(0.0, QColor(0, 0, 0, 152))
            top_grad.setColorAt(1.0, QColor(0, 0, 0, 0))
            painter.fillRect(QRectF(0.0, 0.0, rect.width(), min(58.0, rect.height() * 0.35)), top_grad)

            bot_h = min(74.0, rect.height() * 0.45)
            bot_grad = QLinearGradient(0.0, rect.height() - bot_h, 0.0, rect.height())
            bot_grad.setColorAt(0.0, QColor(0, 0, 0, 0))
            bot_grad.setColorAt(1.0, QColor(0, 0, 0, 204))
            painter.fillRect(QRectF(0.0, rect.height() - bot_h, rect.width(), bot_h), bot_grad)

            pen = QPen(QColor(255, 255, 255, 130), 1.6, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
            painter.setPen(pen)
            w, h = rect.width(), rect.height()
            painter.drawLine(QPoint(int(w - 11), int(h - 5)), QPoint(int(w - 5), int(h - 11)))
            painter.drawLine(QPoint(int(w - 15), int(h - 5)), QPoint(int(w - 5), int(h - 15)))
            painter.drawLine(QPoint(11, int(h - 5)), QPoint(5, int(h - 11)))
        painter.end()

    def enterEvent(self, event):
        self._set_controls_visible(True)
        super().enterEvent(event)

    def leaveEvent(self, event):
        if not self._dragging and not self._resize_edges and not self.seek_slider._dragging:
            self._set_controls_visible(False)
            self._apply_edge_cursor("")
        super().leaveEvent(event)

    def mouseMoveEvent(self, event):
        gpos = event.globalPosition().toPoint()
        if self._resize_edges and (event.buttons() & Qt.MouseButton.LeftButton):
            self._pip._perform_resize(self._resize_edges, self._resize_start_geo, self._resize_start_pos, gpos)
            event.accept()
            return
        if self._dragging and (event.buttons() & Qt.MouseButton.LeftButton):
            self._pip._move_to_global(gpos - self._drag_offset)
            event.accept()
            return
        edges = self._hit_edges(event.position().toPoint())
        self._apply_edge_cursor(edges)
        if not self._controls_visible:
            self._set_controls_visible(True)
        super().mouseMoveEvent(event)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            pos = event.position().toPoint()
            gpos = event.globalPosition().toPoint()
            edges = self._hit_edges(pos)
            if edges:
                self._resize_edges = edges
                self._resize_start_geo = self._pip.active_global_geometry()
                self._resize_start_pos = gpos
                event.accept()
                return
            self._dragging = True
            self._drag_offset = gpos - self._pip.active_global_geometry().topLeft()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            if self._resize_edges:
                self._resize_edges = ""
                self._pip._clamp_to_bounds()
                self._pip.resized_by_user.emit(self._pip.active_global_geometry().width())
                event.accept()
                return
            if self._dragging:
                self._dragging = False
                self._pip._clamp_to_bounds()
                event.accept()
                return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and not self._hit_edges(event.position().toPoint()):
            self._pip.expand_requested.emit()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)


class FloatingPipWindow(QWidget):
    """Mini-reproductor dual: nativo acoplado dentro de Niki (estilo YouTube) o desacoplado sobre otras apps."""
    expand_requested = pyqtSignal()
    close_requested = pyqtSignal()
    play_toggle_requested = pyqtSignal()
    prev_requested = pyqtSignal()
    next_requested = pyqtSignal()
    mute_toggle_requested = pyqtSignal()
    seek_started = pyqtSignal()
    seek_preview = pyqtSignal(int)
    seek_committed = pyqtSignal(int)
    seek_cancelled = pyqtSignal()
    mode_toggle_requested = pyqtSignal(str)  # "docked" | "detached"
    resized_by_user = pyqtSignal(int)

    RADIUS = 14.0
    MIN_VIDEO_W = 220
    MIN_AUDIO_W = 280
    AUDIO_H = 92

    def __init__(self, palette: dict, parent=None, docked: bool = True):
        self._owner_window = parent
        self._docked = bool(docked)
        init_parent = parent if self._docked else None
        init_flags = (
            (Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint)
            if self._docked
            else (
                Qt.WindowType.Window
                | Qt.WindowType.FramelessWindowHint
                | Qt.WindowType.WindowStaysOnTopHint
            )
        )
        super().__init__(init_parent, init_flags)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self._palette = palette
        self._is_video_mode = True
        self._pinned = True
        self._playing = False
        self._muted = False
        self._dragging = False
        self._drag_offset = QPoint(0, 0)
        self._resize_edges = ""
        self._resize_start_geo = QRect()
        self._resize_start_pos = QPoint(0, 0)
        self._user_moved_detached = False
        self._user_moved_docked = False
        self._docked_margin_br = QPoint(22, 22)
        self._video_w = 384
        self._audio_w = 376
        self._cur_ms = 0
        self._dur_ms = 0
        self.thumb_url = ""
        self._inline_video: QWidget | None = None
        self._inline_active = False
        self._inline_geo = QRect()

        self.setObjectName("FloatingPipWindow")
        self.setWindowTitle("Niki PiP")
        self.setWindowIcon(load_niki_window_icon())

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # ---- Video puro edge-to-edge (cero bordes, cero título) ----
        self.video_host = QWidget(self)
        self.video_host.setStyleSheet("background-color: #000000; border: none;")
        self.video_host_lay = QVBoxLayout(self.video_host)
        self.video_host_lay.setContentsMargins(0, 0, 0, 0)
        self.video_host_lay.setSpacing(0)
        root.addWidget(self.video_host, 1)

        # ---- Vista compacta sin título para modo audio ----
        self.audio_host = QWidget(self)
        self.audio_host.setMouseTracking(True)
        ah_root = QVBoxLayout(self.audio_host)
        ah_root.setContentsMargins(12, 10, 10, 8)
        ah_root.setSpacing(6)

        ah_top = QHBoxLayout()
        ah_top.setSpacing(8)
        self.audio_art = QLabel()
        self.audio_art.setFixedSize(48, 48)
        self.audio_art.setAlignment(Qt.AlignmentFlag.AlignCenter)
        ah_top.addWidget(self.audio_art)

        a_col = QVBoxLayout()
        a_col.setSpacing(1)
        self.audio_title_lbl = QLabel("Nada en reproducción")
        self.audio_sub_lbl = QLabel("")
        a_col.addWidget(self.audio_title_lbl)
        a_col.addWidget(self.audio_sub_lbl)
        ah_top.addLayout(a_col, 1)

        self.a_prev_btn = self._mk_btn("Anterior", 26)
        self.a_prev_btn.clicked.connect(self.prev_requested.emit)
        self.a_play_btn = self._mk_btn("Reproducir / Pausar", 30)
        self.a_play_btn.clicked.connect(self.play_toggle_requested.emit)
        self.a_next_btn = self._mk_btn("Siguiente", 26)
        self.a_next_btn.clicked.connect(self.next_requested.emit)
        self.a_mode_btn = self._mk_btn("Desacoplar sobre otras apps", 24)
        self.a_mode_btn.clicked.connect(self.toggle_dock_mode)
        self.a_exp_btn = self._mk_btn("Volver al reproductor", 24)
        self.a_exp_btn.clicked.connect(self.expand_requested.emit)
        self.a_close_btn = self._mk_btn("Cerrar", 24)
        self.a_close_btn.clicked.connect(self.close_requested.emit)

        ah_top.addWidget(self.a_prev_btn)
        ah_top.addWidget(self.a_play_btn)
        ah_top.addWidget(self.a_next_btn)
        ah_top.addWidget(self.a_mode_btn)
        ah_top.addWidget(self.a_exp_btn)
        ah_top.addWidget(self.a_close_btn)
        ah_root.addLayout(ah_top)

        self.audio_seek = ClickJumpSlider(Qt.Orientation.Horizontal, self.audio_host, edge_pad=6.0)
        self.audio_seek.setRange(0, 0)
        self.audio_seek.setFixedHeight(12)
        self.audio_seek.seek_started.connect(self.seek_started.emit)
        self.audio_seek.seek_preview.connect(self.seek_preview.emit)
        self.audio_seek.seek_committed.connect(self.seek_committed.emit)
        self.audio_seek.seek_cancelled.connect(self.seek_cancelled.emit)
        ah_root.addWidget(self.audio_seek)
        self.audio_host.hide()
        root.addWidget(self.audio_host)

        # ---- Overlay flotante sobre el HWND de video ----
        self._overlay = _PipOverlayControls(self, palette)
        self._overlay.set_docked(self._docked)
        self._overlay.hide()

        self._hover_poll = QTimer(self)
        self._hover_poll.setInterval(260 if LOW_END_PC else 220)
        self._hover_poll.timeout.connect(self._on_hover_poll)

        self._apply_dimensions()
        self.update_theme(palette)

    def _mk_btn(self, tooltip: str, size: int = 24) -> QToolButton:
        b = QToolButton(self)
        b.setToolTip(tooltip)
        b.setCursor(Qt.CursorShape.PointingHandCursor)
        b.setFixedSize(size, size)
        b.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        return b

    def is_docked(self) -> bool:
        return self._docked

    def toggle_dock_mode(self):
        next_mode = "detached" if self._docked else "docked"
        self.mode_toggle_requested.emit(next_mode)

    def active_global_geometry(self) -> QRect:
        if self._inline_active and self._inline_video is not None:
            return QRect(self._inline_video.mapToGlobal(QPoint(0, 0)), self._inline_video.size())
        return QRect(self.mapToGlobal(QPoint(0, 0)), self.size())

    def _apply_inline_global_geo(self, g_rect: QRect):
        if self._inline_video is None or self._owner_window is None:
            return
        cw = self._owner_window.centralWidget()
        if cw is None:
            return
        local_tl = cw.mapFromGlobal(g_rect.topLeft())
        self._inline_geo = QRect(local_tl, g_rect.size())
        if self._inline_video.geometry() != self._inline_geo:
            self._inline_video.setGeometry(self._inline_geo)
        self._inline_video.raise_()
        if hasattr(self._inline_video, "set_corner_radius"):
            self._inline_video.set_corner_radius(self.RADIUS)
        self._sync_overlay_geometry()

    def show_docked_inline_video(self, video_widget: QWidget):
        self._docked = True
        self._is_video_mode = True
        self._inline_video = video_widget
        self._inline_active = True
        self.hide()
        self._overlay.setParent(
            self._owner_window,
            Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint,
        )
        self._overlay.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self._overlay.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self._overlay.set_docked(True)
        self._overlay._set_controls_visible(False)
        self._clamp_to_bounds()
        if not video_widget.isVisible():
            video_widget.show()
        video_widget.raise_()
        self._overlay.show()
        self._overlay.raise_()
        if not self._hover_poll.isActive():
            self._hover_poll.start()

    def hide_docked_inline_video(self):
        self._inline_active = False
        self._hover_poll.stop()
        if hasattr(self, "_overlay"):
            self._overlay.hide()

    def is_inline_video_active(self) -> bool:
        return bool(self._inline_active)

    def set_docked(self, docked: bool):
        target = bool(docked)
        if target == self._docked:
            return
        self._docked = target
        was_vis = self.isVisible() or self._inline_active
        self._overlay.hide()
        if self._docked:
            self.setParent(
                self._owner_window,
                Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint,
            )
            self._overlay.setParent(
                self._owner_window if self._is_video_mode else self,
                Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint,
            )
        else:
            self._inline_active = False
            self.setParent(
                None,
                Qt.WindowType.Window
                | Qt.WindowType.FramelessWindowHint
                | (Qt.WindowType.WindowStaysOnTopHint if self._pinned else Qt.WindowType.Widget),
            )
            self._overlay.setParent(
                self,
                Qt.WindowType.Tool
                | Qt.WindowType.FramelessWindowHint
                | (Qt.WindowType.WindowStaysOnTopHint if self._pinned else Qt.WindowType.Widget),
            )
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self._overlay.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self._overlay.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self._overlay.set_docked(self._docked)
        self._refresh_audio_mode_btn()
        self._apply_dimensions()
        if was_vis and not self._docked:
            self.show_pip()

    def set_quality_badge(self, text: str):
        if hasattr(self, "_overlay"):
            self._overlay.set_quality_text(text)

    def _bounds_rect(self) -> QRect:
        if self._docked and self._owner_window is not None and self._owner_window.isVisible():
            origin = self._owner_window.mapToGlobal(QPoint(0, 0))
            ow = self._owner_window.width()
            oh = self._owner_window.height()
            left_pad = 84 if hasattr(self._owner_window, "nav_rail") and self._owner_window.nav_rail.isVisible() else 10
            top_pad = 68 if hasattr(self._owner_window, "top_bar") and self._owner_window.top_bar.isVisible() else 10
            return QRect(
                origin.x() + left_pad,
                origin.y() + top_pad,
                max(260, ow - left_pad - 12),
                max(150, oh - top_pad - 12),
            )
        scr = self.screen() or (self._owner_window.screen() if self._owner_window else None) or QApplication.primaryScreen()
        if scr is not None:
            return scr.availableGeometry()
        return QRect(0, 0, 1280, 720)

    def _max_video_width(self) -> int:
        bounds = self._bounds_rect()
        if self._docked:
            return max(self.MIN_VIDEO_W, min(680, int(bounds.width() * 0.62)))
        return max(420, min(1280, int(bounds.width() * 0.85)))

    def _apply_dimensions(self):
        if self._is_video_mode:
            w = max(self.MIN_VIDEO_W, min(self._max_video_width(), int(self._video_w)))
            h = max(124, int(round(w * 9.0 / 16.0)))
            self._video_w = w
            self.video_host.show()
            self.audio_host.hide()
        else:
            max_aw = max(self.MIN_AUDIO_W, min(680, self._bounds_rect().width() - 16))
            w = max(self.MIN_AUDIO_W, min(max_aw, int(self._audio_w)))
            h = self.AUDIO_H
            self._audio_w = w
            self.video_host.hide()
            self.audio_host.show()
        if self._inline_active:
            self._clamp_to_bounds()
            return
        self.setMinimumSize(self.MIN_VIDEO_W if self._is_video_mode else self.MIN_AUDIO_W, 124 if self._is_video_mode else self.AUDIO_H)
        self.setMaximumSize(16777215, 16777215)
        self.resize(w, h)
        self.setMask(make_rounded_mask(w, h, self.RADIUS))
        self._sync_overlay_geometry()
        self._clamp_to_bounds()

    def _move_to_global(self, gpos: QPoint):
        bounds = self._bounds_rect()
        cur_w = self.active_global_geometry().width()
        cur_h = self.active_global_geometry().height()
        nx = max(bounds.left() + 6, min(bounds.right() - cur_w - 6, gpos.x()))
        ny = max(bounds.top() + 6, min(bounds.bottom() - cur_h - 6, gpos.y()))
        if self._inline_active:
            self._user_moved_docked = True
            self._docked_margin_br = QPoint(
                max(8, bounds.right() - (nx + cur_w)),
                max(8, bounds.bottom() - (ny + cur_h)),
            )
            self._apply_inline_global_geo(QRect(nx, ny, cur_w, cur_h))
            return
        self.move(nx, ny)
        if self._docked:
            self._user_moved_docked = True
            self._docked_margin_br = QPoint(
                max(8, bounds.right() - (nx + self.width())),
                max(8, bounds.bottom() - (ny + self.height())),
            )
        else:
            self._user_moved_detached = True

    def _perform_resize(self, edges: str, start_geo: QRect, start_pos: QPoint, cur_pos: QPoint):
        dx = cur_pos.x() - start_pos.x()
        dy = cur_pos.y() - start_pos.y()
        left, top, right, bottom = start_geo.left(), start_geo.top(), start_geo.right(), start_geo.bottom()

        if self._is_video_mode:
            if "r" in edges:
                new_w = start_geo.width() + dx
            elif "l" in edges:
                new_w = start_geo.width() - dx
            elif "b" in edges:
                new_w = int(round((start_geo.height() + dy) * 16.0 / 9.0))
            elif "t" in edges:
                new_w = int(round((start_geo.height() - dy) * 16.0 / 9.0))
            else:
                new_w = start_geo.width()

            new_w = max(self.MIN_VIDEO_W, min(self._max_video_width(), new_w))
            new_h = max(124, int(round(new_w * 9.0 / 16.0)))
            self._video_w = new_w

            nx = (right - new_w + 1) if "l" in edges else left
            ny = (bottom - new_h + 1) if "t" in edges else top
            if self._inline_active:
                self._user_moved_docked = True
                bounds = self._bounds_rect()
                self._docked_margin_br = QPoint(
                    max(8, bounds.right() - (nx + new_w)),
                    max(8, bounds.bottom() - (ny + new_h)),
                )
                self._apply_inline_global_geo(QRect(nx, ny, new_w, new_h))
                return
            if self._docked:
                self._user_moved_docked = True
            else:
                self._user_moved_detached = True
            self.setGeometry(nx, ny, new_w, new_h)
        else:
            if "r" in edges:
                new_w = start_geo.width() + dx
            elif "l" in edges:
                new_w = start_geo.width() - dx
            else:
                new_w = start_geo.width()
            new_w = max(self.MIN_AUDIO_W, min(680, new_w))
            self._audio_w = new_w
            nx = (right - new_w + 1) if "l" in edges else left
            if self._docked:
                self._user_moved_docked = True
            else:
                self._user_moved_detached = True
            self.setGeometry(nx, top, new_w, self.AUDIO_H)

    def _sync_overlay_geometry(self):
        if not hasattr(self, "_overlay"):
            return
        if self._inline_active and self._inline_video is not None and self._inline_video.isVisible():
            geo = self.active_global_geometry()
            if self._overlay.geometry() != geo:
                self._overlay.setGeometry(geo)
            self._overlay.adapt_to_size(geo.width(), geo.height())
            return
        if not self._is_video_mode or not self.isVisible():
            self._overlay.hide()
            return
        geo = QRect(self.mapToGlobal(QPoint(0, 0)), self.size())
        if self._overlay.geometry() != geo:
            self._overlay.setGeometry(geo)
        self._overlay.adapt_to_size(geo.width(), geo.height())

    def _on_hover_poll(self):
        active_vid = self._inline_active and self._inline_video is not None and self._inline_video.isVisible()
        if not active_vid and (not self.isVisible() or not self._is_video_mode):
            self._hover_poll.stop()
            self._overlay.hide()
            return
        if self._docked and self._owner_window is not None:
            if (self._owner_window.windowState() & Qt.WindowState.WindowMinimized) or not self._owner_window.isVisible():
                self._overlay.hide()
                return
            if QApplication.activeModalWidget() is not None or QApplication.activeWindow() not in (self._owner_window, self, self._overlay):
                if self._overlay._controls_visible:
                    self._overlay._set_controls_visible(False)
                if self._inline_active and self._overlay.isVisible():
                    self._overlay.hide()
                return
            if self._inline_active and not self._overlay.isVisible():
                self._overlay.show()
                self._overlay.raise_()
        if self._overlay._dragging or self._overlay._resize_edges or self._overlay.seek_slider._dragging:
            return
        inside = self.active_global_geometry().contains(QCursor.pos())
        if not inside and self._overlay._controls_visible:
            self._overlay._set_controls_visible(False)

    def _clamp_to_bounds(self):
        bounds = self._bounds_rect()
        if self._inline_active:
            w = max(self.MIN_VIDEO_W, min(self._max_video_width(), int(self._video_w)))
            h = max(124, int(round(w * 9.0 / 16.0)))
            if not self._user_moved_docked:
                nx = bounds.right() - w - 22
                ny = bounds.bottom() - h - 22
            else:
                nx = bounds.right() - w - self._docked_margin_br.x()
                ny = bounds.bottom() - h - self._docked_margin_br.y()
            nx = max(bounds.left() + 6, min(bounds.right() - w - 6, nx))
            ny = max(bounds.top() + 6, min(bounds.bottom() - h - 6, ny))
            self._apply_inline_global_geo(QRect(nx, ny, w, h))
            return
        if self._docked:
            if not self._user_moved_docked:
                nx = bounds.right() - self.width() - 22
                ny = bounds.bottom() - self.height() - 22
            else:
                nx = bounds.right() - self.width() - self._docked_margin_br.x()
                ny = bounds.bottom() - self.height() - self._docked_margin_br.y()
            nx = max(bounds.left() + 6, min(bounds.right() - self.width() - 6, nx))
            ny = max(bounds.top() + 6, min(bounds.bottom() - self.height() - 6, ny))
            self.move(nx, ny)
        else:
            if not self._user_moved_detached:
                self.move(bounds.right() - self.width() - 22, bounds.bottom() - self.height() - 22)
            else:
                nx = max(bounds.left() + 8, min(bounds.right() - self.width() - 8, self.x()))
                ny = max(bounds.top() + 8, min(bounds.bottom() - self.height() - 8, self.y()))
                self.move(nx, ny)
        self._sync_overlay_geometry()

    def sync_docked_anchor(self):
        if self._inline_active:
            self._clamp_to_bounds()
            return
        if self._docked and self.isVisible():
            max_w = self._max_video_width()
            if self._is_video_mode and self.width() > max_w:
                self._video_w = max_w
                self._apply_dimensions()
            else:
                self._clamp_to_bounds()

    def _apply_pin_native(self):
        want_topmost = (not self._docked) and self._pinned
        if os.name == "nt":
            try:
                user32 = ctypes.windll.user32
                HWND_TOPMOST = ctypes.c_void_p(-1)
                HWND_NOTOPMOST = ctypes.c_void_p(-2)
                flag = HWND_TOPMOST if want_topmost else HWND_NOTOPMOST
                # SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE
                user32.SetWindowPos(ctypes.c_void_p(int(self.winId())), flag, 0, 0, 0, 0, 0x0013)
                if hasattr(self, "_overlay") and self._overlay.isVisible():
                    user32.SetWindowPos(ctypes.c_void_p(int(self._overlay.winId())), flag, 0, 0, 0, 0, 0x0013)
                return
            except Exception:
                pass
        was_vis = self.isVisible()
        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, want_topmost)
        if hasattr(self, "_overlay"):
            self._overlay.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, want_topmost)
        if was_vis:
            self.show()
            if self._is_video_mode:
                self._overlay.show()

    def toggle_pin(self):
        if self._docked:
            return
        self._pinned = not self._pinned
        if hasattr(self, "_overlay"):
            self._overlay.set_pinned(self._pinned)
        self._apply_pin_native()

    def set_video_mode(self, is_video: bool):
        target = bool(is_video)
        if target != self._is_video_mode:
            self._is_video_mode = target
            self._apply_dimensions()
            if self.isVisible():
                self.show_pip()

    def set_item(self, item: dict | None, pm: QPixmap | None = None):
        if item is None:
            self.thumb_url = ""
            self.audio_title_lbl.setText("Nada en reproducción")
            self.audio_sub_lbl.setText("")
            return
        title = str(item.get("title") or "Reproduciendo").strip()
        artist = str(item.get("artist") or item.get("platform_name") or "").strip()
        self.thumb_url = str(item.get("thumbnail") or "").strip()
        self.audio_title_lbl.setText(title if len(title) <= 28 else title[:25] + "…")
        self.audio_title_lbl.setToolTip(title)
        self.audio_sub_lbl.setText(artist if len(artist) <= 28 else artist[:25] + "…")
        if pm is not None and not pm.isNull():
            self.set_art_pixmap(pm)
        else:
            bg = self._palette["surface_container_high"]
            fg = str(item.get("platform_color") or self._palette["primary"])
            self.audio_art.setPixmap(make_badge_pixmap("music_note", bg, fg, 48, 11))

    def set_art_pixmap(self, pm: QPixmap):
        if pm is None or pm.isNull():
            return
        self.audio_art.setPixmap(round_pixmap(pm, 48, 48, 11))

    def set_playing(self, playing: bool):
        self._playing = bool(playing)
        self._overlay.set_playing(self._playing)
        self.a_play_btn.setIcon(make_icon("pause" if self._playing else "play", self._palette["on_primary"], 16))

    def set_muted(self, muted: bool):
        self._muted = bool(muted)
        self._overlay.set_muted(self._muted)

    def set_duration(self, dur_ms: int):
        self._dur_ms = max(0, int(dur_ms or 0))
        self._overlay.seek_slider.setRange(0, self._dur_ms)
        self.audio_seek.setRange(0, self._dur_ms)
        self._overlay.set_time_text(f"{_ms_to_clock(self._cur_ms)} / {_ms_to_clock(self._dur_ms)}")

    def set_position(self, pos_ms: int):
        self._cur_ms = max(0, int(pos_ms or 0))
        if not self._overlay.seek_slider._dragging:
            self._overlay.seek_slider.setValue(self._cur_ms)
        if not self.audio_seek._dragging:
            self.audio_seek.setValue(self._cur_ms)
        self._overlay.set_time_text(f"{_ms_to_clock(self._cur_ms)} / {_ms_to_clock(self._dur_ms)}")

    def _refresh_audio_mode_btn(self):
        fg_var = self._palette["on_surface_variant"]
        if self._docked:
            self.a_mode_btn.setToolTip("Desacoplar sobre otras apps")
            self.a_mode_btn.setIcon(make_icon("open_external", fg_var, 13))
        else:
            self.a_mode_btn.setToolTip("Acoplar dentro de Niki")
            self.a_mode_btn.setIcon(make_icon("pip", self._palette["primary"], 13))

    def update_theme(self, palette: dict):
        self._palette = palette
        bg = palette["card"]
        fg = palette["on_surface"]
        fg_var = palette["on_surface_variant"]
        pri = palette["primary"]
        self.setStyleSheet(f"QWidget#FloatingPipWindow {{ background-color: {bg}; border: none; }}")
        self.audio_host.setStyleSheet(f"background-color: {palette['surface_container']}; border: none;")
        self.audio_title_lbl.setStyleSheet(f"color: {fg}; font-size: 12px; font-weight: 700; background: transparent;")
        self.audio_sub_lbl.setStyleSheet(f"color: {fg_var}; font-size: 11px; background: transparent;")
        btn_css = (
            "QToolButton { background: transparent; border: none; border-radius: 12px; }"
            f"QToolButton:hover {{ background-color: {palette['surface_container_high']}; }}"
        )
        for b in (self.a_prev_btn, self.a_next_btn, self.a_mode_btn, self.a_exp_btn, self.a_close_btn):
            b.setStyleSheet(btn_css)
        self.a_play_btn.setStyleSheet(
            f"QToolButton {{ background-color: {pri}; border: none; border-radius: 15px; }}"
            f"QToolButton:hover {{ background-color: {palette['primary_hover']}; }}"
        )
        self.a_prev_btn.setIcon(make_icon("skip_prev", fg, 15))
        self.a_next_btn.setIcon(make_icon("skip_next", fg, 15))
        self._refresh_audio_mode_btn()
        self.a_exp_btn.setIcon(make_icon("fullscreen", fg_var, 14))
        self.a_close_btn.setIcon(make_icon("close", fg_var, 14))
        self.audio_seek.set_sleek_theme(
            fill_hex=pri,
            hover_hex=palette["primary_hover"],
            track_rgba=(255, 255, 255, 60) if _is_dark_palette(palette) else (0, 0, 0, 38),
            thumb_hex=pri,
            ring_hex="#FFFFFF",
            track_h=3.0,
            thumb_r=4.5,
            edge_pad=6.0,
        )
        self._overlay.update_theme(palette)
        self.set_playing(self._playing)

    def show_pip(self):
        self._clamp_to_bounds()
        self.show()
        self.raise_()
        if self._is_video_mode:
            self._sync_overlay_geometry()
            self._overlay.show()
            self._overlay.raise_()
            if not self._hover_poll.isActive():
                self._hover_poll.start()
        else:
            self._hover_poll.stop()
            self._overlay.hide()
        self._apply_pin_native()

    def hideEvent(self, event):
        self._hover_poll.stop()
        if hasattr(self, "_overlay"):
            self._overlay.hide()
        super().hideEvent(event)

    def moveEvent(self, event):
        super().moveEvent(event)
        self._sync_overlay_geometry()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.setMask(make_rounded_mask(self.width(), self.height(), self.RADIUS))
        self._sync_overlay_geometry()

    def mousePressEvent(self, event):
        if not self._is_video_mode and event.button() == Qt.MouseButton.LeftButton:
            pos = event.position().toPoint()
            gpos = event.globalPosition().toPoint()
            if pos.x() <= 10:
                self._resize_edges = "l"
                self._resize_start_geo = self.geometry()
                self._resize_start_pos = gpos
            elif pos.x() >= self.width() - 10:
                self._resize_edges = "r"
                self._resize_start_geo = self.geometry()
                self._resize_start_pos = gpos
            else:
                self._dragging = True
                self._drag_offset = gpos - self.frameGeometry().topLeft()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if not self._is_video_mode:
            gpos = event.globalPosition().toPoint()
            if self._resize_edges and (event.buttons() & Qt.MouseButton.LeftButton):
                self._perform_resize(self._resize_edges, self._resize_start_geo, self._resize_start_pos, gpos)
                event.accept()
                return
            if self._dragging and (event.buttons() & Qt.MouseButton.LeftButton):
                self._move_to_global(gpos - self._drag_offset)
                event.accept()
                return
            pos = event.position().toPoint()
            if pos.x() <= 10 or pos.x() >= self.width() - 10:
                self.setCursor(Qt.CursorShape.SizeHorCursor)
            else:
                self.setCursor(Qt.CursorShape.ArrowCursor)
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._resize_edges = ""
            self._dragging = False
            self._clamp_to_bounds()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.expand_requested.emit()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)


# =============================================================================
#  DESCARGA Y FFMPEG PERSISTENTE (AUTO-INSTALABLE EN %APPDATA%\niki\bin)
# =============================================================================

_PENDING_FORMAT_WORKERS: list = []
_CACHED_FFMPEG_DIR: str | None = None
_FFMPEG_CHECKED = False


DOWNLOADS_INDEX_FILE = _NIKI_DOWNLOADS_INDEX_FILE
_AUDIO_EXTS = {".mp3", ".m4a", ".opus", ".ogg", ".flac", ".wav", ".aac", ".wma"}
_VIDEO_EXTS = {".mp4", ".mkv", ".mov", ".avi", ".m4v", ".webm", ".flv"}
_PARTIAL_EXTS = {".part", ".tmp", ".ytdl"}


def _get_special_user_dir(win_guid: str, xdg_key: str, fallback_name: str) -> Path:
    if os.name == "nt":
        try:
            import winreg
            sub_key = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders"
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, sub_key) as key:
                val, _ = winreg.QueryValueEx(key, win_guid)
                expanded = Path(os.path.expandvars(str(val)))
                if expanded.exists():
                    return expanded
        except Exception:
            pass
    elif sys.platform.startswith("linux"):
        try:
            proc = subprocess.run(
                ["xdg-user-dir", xdg_key],
                capture_output=True,
                text=True,
                timeout=3,
            )
            out = (proc.stdout or "").strip()
            if proc.returncode == 0 and out and Path(out).is_dir():
                return Path(out)
        except Exception:
            pass
    target = Path.home() / fallback_name
    target.mkdir(parents=True, exist_ok=True)
    return target


def get_music_downloads_dir() -> Path:
    base = _get_special_user_dir("{4BD8D571-6D19-48D3-BE97-422220080E43}", "MUSIC", "Music")
    dest = base / "Niki"
    dest.mkdir(parents=True, exist_ok=True)
    return dest


def get_video_downloads_dir() -> Path:
    base = _get_special_user_dir("{18989B1D-99B5-455B-841C-AB7C74E4DDFC}", "VIDEOS", "Videos")
    dest = base / "Niki"
    dest.mkdir(parents=True, exist_ok=True)
    return dest


def get_downloads_dir(mode: str = "video") -> Path:
    return get_music_downloads_dir() if mode == "audio" else get_video_downloads_dir()


def open_file_in_os(filepath: str):
    p = Path(filepath)
    if p.exists():
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(p.resolve())))


def open_folder_select_file(filepath: str, fallback_dir: Path | None = None):
    p = Path(filepath) if filepath else None
    if p and p.is_file():
        if os.name == "nt":
            try:
                subprocess.Popen(["explorer", f"/select,{str(p.resolve())}"])
                return
            except Exception:
                pass
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(p.parent.resolve())))
        return
    folder = p.parent if (p and p.parent.exists()) else fallback_dir
    if folder:
        folder.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder.resolve())))


_CHIME_LOCK = threading.Lock()
_LAST_CHIME_MONOTONIC = 0.0
_CHIME_WAV_FILE = _NIKI_CHIME_WAV_FILE


def _midi_msg(status: int, data1: int = 0, data2: int = 0) -> int:
    return (status & 0xFF) | ((data1 & 0x7F) << 8) | ((data2 & 0x7F) << 16)


def _play_winmm_midi_chime(vol_scale: float) -> bool:
    if os.name != "nt":
        return False
    try:
        from ctypes import wintypes

        winmm = ctypes.WinDLL("winmm")
        winmm.midiOutOpen.argtypes = [
            ctypes.POINTER(ctypes.c_void_p),
            wintypes.UINT,
            ctypes.c_void_p,
            ctypes.c_void_p,
            wintypes.DWORD,
        ]
        winmm.midiOutOpen.restype = wintypes.UINT
        winmm.midiOutShortMsg.argtypes = [ctypes.c_void_p, wintypes.DWORD]
        winmm.midiOutShortMsg.restype = wintypes.UINT
        winmm.midiOutClose.argtypes = [ctypes.c_void_p]
        winmm.midiOutClose.restype = wintypes.UINT

        h_midi = ctypes.c_void_p()
        if winmm.midiOutOpen(ctypes.byref(h_midi), 0, None, None, 0) != 0 or not h_midi.value:
            return False

        try:
            scale = max(0.25, min(1.0, float(vol_scale)))

            def _vel(base: int) -> int:
                return max(18, min(115, int(round(base * scale))))

            # Volumen de canal + instrumentos elegantes: Canal 0 = Rhodes (4), Canal 1 = Celesta (8)
            winmm.midiOutShortMsg(h_midi, _midi_msg(0xB0, 7, 108))
            winmm.midiOutShortMsg(h_midi, _midi_msg(0xB1, 7, 114))
            winmm.midiOutShortMsg(h_midi, _midi_msg(0xC0, 4))
            winmm.midiOutShortMsg(h_midi, _midi_msg(0xC1, 8))

            # Base cálida C4 + G4 en Electric Piano
            winmm.midiOutShortMsg(h_midi, _midi_msg(0x90, 60, _vel(52)))
            winmm.midiOutShortMsg(h_midi, _midi_msg(0x90, 67, _vel(44)))

            # Cascada ascendente Cmaj9 en Celesta (C5 -> E5 -> G5 -> B5 -> D6)
            cascade = (
                (72, 64, 0.085),
                (76, 68, 0.085),
                (79, 72, 0.085),
                (83, 76, 0.095),
                (86, 84, 1.050),
            )
            for note, base_v, delay_s in cascade:
                winmm.midiOutShortMsg(h_midi, _midi_msg(0x91, note, _vel(base_v)))
                time.sleep(delay_s)

            for note, _, _ in cascade:
                winmm.midiOutShortMsg(h_midi, _midi_msg(0x81, note, 0))
            winmm.midiOutShortMsg(h_midi, _midi_msg(0x80, 60, 0))
            winmm.midiOutShortMsg(h_midi, _midi_msg(0x80, 67, 0))
            winmm.midiOutShortMsg(h_midi, _midi_msg(0xB0, 123, 0))
            winmm.midiOutShortMsg(h_midi, _midi_msg(0xB1, 123, 0))
            return True
        finally:
            winmm.midiOutClose(h_midi)
    except Exception:
        return False


def _ensure_chime_wav() -> Path | None:
    try:
        if _CHIME_WAV_FILE.is_file() and _CHIME_WAV_FILE.stat().st_size > 8000:
            return _CHIME_WAV_FILE
        _CHIME_WAV_FILE.parent.mkdir(parents=True, exist_ok=True)
        sr = 44100
        dur_s = 1.55
        total_samples = int(sr * dur_s)
        events = [
            (0.00, 261.63, 0.14, 1.35),
            (0.00, 392.00, 0.10, 1.30),
            (0.00, 523.25, 0.22, 0.90),
            (0.085, 659.25, 0.22, 0.90),
            (0.170, 783.99, 0.23, 0.95),
            (0.255, 987.77, 0.24, 1.00),
            (0.350, 1174.66, 0.26, 1.15),
        ]
        buf = bytearray(total_samples * 4)
        for i in range(total_samples):
            t = i / float(sr)
            sample = 0.0
            for start_t, freq, amp, decay in events:
                dt = t - start_t
                if dt < 0.0:
                    continue
                attack = min(1.0, dt / 0.008)
                env = attack * math.exp(-dt * (3.4 / decay))
                tone = (
                    0.72 * math.sin(2.0 * math.pi * freq * dt)
                    + 0.22 * math.sin(2.0 * math.pi * (freq * 2.0) * dt) * math.exp(-dt * 6.0)
                    + 0.06 * math.sin(2.0 * math.pi * (freq * 3.0) * dt) * math.exp(-dt * 10.0)
                )
                sample += amp * env * tone
            val = max(-32767, min(32767, int(sample * 22000.0)))
            struct.pack_into("<hh", buf, i * 4, val, val)
        tmp = _CHIME_WAV_FILE.with_suffix(".tmp.wav")
        with wave.open(str(tmp), "wb") as wf:
            wf.setnchannels(2)
            wf.setsampwidth(2)
            wf.setframerate(sr)
            wf.writeframes(buf)
        os.replace(tmp, _CHIME_WAV_FILE)
        return _CHIME_WAV_FILE
    except Exception:
        return None


def _play_chime_wav_fallback():
    wav_path = _ensure_chime_wav()
    if wav_path is None:
        return
    if os.name == "nt":
        try:
            import winsound
            winsound.PlaySound(str(wav_path), winsound.SND_FILENAME | winsound.SND_ASYNC)
        except Exception:
            pass
    elif sys.platform == "darwin":
        try:
            subprocess.Popen(["afplay", str(wav_path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:
            pass
    else:
        for player_cmd in ("paplay", "aplay"):
            if shutil.which(player_cmd):
                try:
                    subprocess.Popen([player_cmd, str(wav_path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                except Exception:
                    pass
                break


def play_download_complete_midi(volume_pct: int = 85, force: bool = False):
    global _LAST_CHIME_MONOTONIC
    now = time.monotonic()
    with _CHIME_LOCK:
        if not force and (now - _LAST_CHIME_MONOTONIC) < 0.65:
            return
        _LAST_CHIME_MONOTONIC = now

    vol_scale = max(0.25, min(1.0, int(volume_pct) / 100.0))

    def _run():
        if not _play_winmm_midi_chime(vol_scale):
            _play_chime_wav_fallback()

    threading.Thread(target=_run, daemon=True, name="niki_midi_chime").start()


class DownloadsIndex:
    """Registro local de metadatos (miniatura, artista, origen) para descargas de Niki."""

    def __init__(self):
        ensure_storage_dirs()
        self._items: dict[str, dict] = {}
        self.load()

    @staticmethod
    def _norm(path_str: str) -> str:
        return os.path.normcase(os.path.normpath(str(path_str or "")))

    def load(self):
        if DOWNLOADS_INDEX_FILE.is_file():
            try:
                raw = json.loads(DOWNLOADS_INDEX_FILE.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    self._items = raw
            except Exception:
                self._items = {}

    def save(self):
        try:
            DOWNLOADS_INDEX_FILE.write_text(
                json.dumps(self._items, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception:
            pass

    def record(self, filepath: str, item_meta: dict, mode: str):
        if not filepath:
            return
        key = self._norm(filepath)
        p = Path(filepath)
        try:
            size_bytes = p.stat().st_size if p.is_file() else 0
        except OSError:
            size_bytes = 0
        self._items[key] = {
            "filepath": str(p.resolve()) if p.exists() else filepath,
            "title": str(item_meta.get("title") or p.stem),
            "artist": str(item_meta.get("artist") or ""),
            "thumbnail": str(item_meta.get("thumbnail") or ""),
            "platform": str(item_meta.get("platform") or "local"),
            "platform_name": str(item_meta.get("platform_name") or "Descarga"),
            "platform_color": str(item_meta.get("platform_color") or "#0B57D0"),
            "url": str(item_meta.get("url") or ""),
            "duration": int(item_meta.get("duration") or 0),
            "duration_text": str(item_meta.get("duration_text") or ""),
            "mode": "audio" if mode == "audio" else "video",
            "size_bytes": size_bytes,
            "downloaded_at": datetime.datetime.now().isoformat(timespec="seconds"),
        }
        self.save()

    def get(self, filepath: str) -> dict | None:
        return self._items.get(self._norm(filepath))

    def remove(self, filepath: str):
        key = self._norm(filepath)
        if key in self._items:
            self._items.pop(key, None)
            self.save()


def _ffmpeg_exe_name() -> str:
    return "ffmpeg.exe" if os.name == "nt" else "ffmpeg"


def _ffprobe_exe_name() -> str:
    return "ffprobe.exe" if os.name == "nt" else "ffprobe"


def _ensure_bin_in_path(bin_dir: Path):
    dir_str = str(bin_dir)
    current = os.environ.get("PATH", "")
    parts = [p for p in current.split(os.pathsep) if p]
    norm_target = os.path.normcase(os.path.normpath(dir_str))
    if not any(os.path.normcase(os.path.normpath(p)) == norm_target for p in parts):
        os.environ["PATH"] = dir_str + (os.pathsep + current if current else "")


def _verify_ffmpeg_binary(exe_path: Path) -> bool:
    if not exe_path.is_file():
        return False
    try:
        if exe_path.stat().st_size < 1_000_000:
            return False
    except OSError:
        return False
    kwargs = {"capture_output": True, "text": True, "timeout": 12}
    kwargs.update(win_silent_subprocess_kwargs())
    try:
        proc = subprocess.run([str(exe_path), "-version"], **kwargs)
        return proc.returncode == 0
    except Exception:
        return False


def find_ffmpeg_dir(force_recheck: bool = False) -> str | None:
    global _CACHED_FFMPEG_DIR, _FFMPEG_CHECKED
    if _FFMPEG_CHECKED and not force_recheck:
        if _CACHED_FFMPEG_DIR and (Path(_CACHED_FFMPEG_DIR) / _ffmpeg_exe_name()).is_file():
            return _CACHED_FFMPEG_DIR
        if _CACHED_FFMPEG_DIR is None:
            return None

    local_exe = FFMPEG_BIN_DIR / _ffmpeg_exe_name()
    if _verify_ffmpeg_binary(local_exe):
        _ensure_bin_in_path(FFMPEG_BIN_DIR)
        _CACHED_FFMPEG_DIR = str(FFMPEG_BIN_DIR)
        _FFMPEG_CHECKED = True
        return _CACHED_FFMPEG_DIR
    sys_exe = shutil.which("ffmpeg")
    if sys_exe:
        _CACHED_FFMPEG_DIR = str(Path(sys_exe).parent)
        _FFMPEG_CHECKED = True
        return _CACHED_FFMPEG_DIR
    try:
        import imageio_ffmpeg
        bundled = Path(imageio_ffmpeg.get_ffmpeg_exe())
        if _verify_ffmpeg_binary(bundled):
            FFMPEG_BIN_DIR.mkdir(parents=True, exist_ok=True)
            shutil.copy2(bundled, local_exe)
            if os.name != "nt":
                os.chmod(local_exe, 0o755)
            _ensure_bin_in_path(FFMPEG_BIN_DIR)
            _CACHED_FFMPEG_DIR = str(FFMPEG_BIN_DIR)
            _FFMPEG_CHECKED = True
            return _CACHED_FFMPEG_DIR
    except Exception:
        pass
    _CACHED_FFMPEG_DIR = None
    _FFMPEG_CHECKED = True
    return None


def _ffmpeg_download_candidates() -> list[tuple[str, str]]:
    machine = platform.machine().lower()
    is_arm = "arm64" in machine or "aarch64" in machine
    is_64 = sys.maxsize > 2**32 or "64" in machine
    if os.name == "nt":
        if is_arm:
            return [("yt-dlp/FFmpeg-Builds (winarm64)", "https://github.com/yt-dlp/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-winarm64-gpl.zip")]
        if is_64:
            return [
                ("yt-dlp/FFmpeg-Builds (win64)", "https://github.com/yt-dlp/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win64-gpl.zip"),
                ("gyan.dev (essentials)", "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip"),
            ]
        return [("yt-dlp/FFmpeg-Builds (win32)", "https://github.com/yt-dlp/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win32-gpl.zip")]
    if sys.platform.startswith("linux"):
        if is_arm:
            return [("yt-dlp/FFmpeg-Builds (linuxarm64)", "https://github.com/yt-dlp/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-linuxarm64-gpl.tar.xz")]
        if is_64:
            return [("yt-dlp/FFmpeg-Builds (linux64)", "https://github.com/yt-dlp/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-linux64-gpl.tar.xz")]
    return []


def _download_file_stream(url: str, dest: Path, label: str, progress_cb=None):
    req = urllib.request.Request(url, headers={"User-Agent": HTTP_UA})
    with urllib.request.urlopen(req, timeout=35, context=get_ssl_context()) as resp, open(dest, "wb") as out:
        total = int(resp.headers.get("Content-Length") or 0)
        read_bytes = 0
        last_pct = -1
        while True:
            chunk = resp.read(65536)
            if not chunk:
                break
            out.write(chunk)
            read_bytes += len(chunk)
            if progress_cb:
                if total > 0:
                    pct = int(read_bytes * 85 / total)
                    if pct != last_pct:
                        last_pct = pct
                        progress_cb(
                            max(1, min(pct, 85)),
                            f"Descargando ffmpeg ({label}): {read_bytes / 1048576:.1f} / {total / 1048576:.1f} MB",
                        )
                elif read_bytes % (512 * 1024) < 65536:
                    progress_cb(40, f"Descargando ffmpeg ({label}): {read_bytes / 1048576:.1f} MB...")


def _extract_ffmpeg_from_archive(archive_path: Path, dest_dir: Path) -> bool:
    targets = {_ffmpeg_exe_name().lower(), _ffprobe_exe_name().lower()}
    extracted_ffmpeg = False
    if archive_path.suffix.lower() == ".zip":
        with zipfile.ZipFile(archive_path, "r") as zf:
            for member in zf.infolist():
                if member.is_dir():
                    continue
                base = Path(member.filename).name.lower()
                if base in targets:
                    out_file = dest_dir / (_ffmpeg_exe_name() if base == _ffmpeg_exe_name().lower() else _ffprobe_exe_name())
                    tmp_out = out_file.with_suffix(out_file.suffix + ".tmp")
                    with zf.open(member, "r") as src, open(tmp_out, "wb") as dst:
                        shutil.copyfileobj(src, dst, length=65536)
                    os.replace(tmp_out, out_file)
                    if base == _ffmpeg_exe_name().lower():
                        extracted_ffmpeg = True
    else:
        with tarfile.open(archive_path, "r:*") as tf:
            for member in tf.getmembers():
                if not member.isfile():
                    continue
                base = os.path.basename(member.name).lower()
                if base in targets:
                    src = tf.extractfile(member)
                    if src is None:
                        continue
                    out_file = dest_dir / (_ffmpeg_exe_name() if base == _ffmpeg_exe_name().lower() else _ffprobe_exe_name())
                    tmp_out = out_file.with_suffix(out_file.suffix + ".tmp")
                    with src, open(tmp_out, "wb") as dst:
                        shutil.copyfileobj(src, dst, length=65536)
                    os.chmod(tmp_out, 0o755)
                    os.replace(tmp_out, out_file)
                    if base == _ffmpeg_exe_name().lower():
                        extracted_ffmpeg = True
    return extracted_ffmpeg


def _install_ffmpeg_via_pip(dest_dir: Path, progress_cb=None) -> bool:
    if is_frozen():
        return False
    if progress_cb:
        progress_cb(30, "Probando respaldo automático (imageio-ffmpeg)...")
    cmd = [sys.executable, "-m", "pip", "install", "--upgrade", "--progress-bar", "off", "imageio-ffmpeg"]
    kwargs = {"capture_output": True, "text": True}
    kwargs.update(win_silent_subprocess_kwargs())
    proc = subprocess.run(cmd, **kwargs)
    if proc.returncode != 0:
        in_venv = sys.prefix != getattr(sys, "base_prefix", sys.prefix)
        if not in_venv:
            proc = subprocess.run(
                [sys.executable, "-m", "pip", "install", "--upgrade", "--user", "--progress-bar", "off", "imageio-ffmpeg"],
                **kwargs,
            )
    if proc.returncode != 0:
        return False
    importlib.invalidate_caches()
    try:
        import imageio_ffmpeg
        bundled = Path(imageio_ffmpeg.get_ffmpeg_exe())
        local_exe = dest_dir / _ffmpeg_exe_name()
        if _verify_ffmpeg_binary(bundled):
            shutil.copy2(bundled, local_exe)
            if os.name != "nt":
                os.chmod(local_exe, 0o755)
            return _verify_ffmpeg_binary(local_exe)
    except Exception:
        return False
    return False


def install_ffmpeg_persistent(progress_cb=None) -> tuple[bool, str, str]:
    global _CACHED_FFMPEG_DIR, _FFMPEG_CHECKED
    existing = find_ffmpeg_dir(force_recheck=True)
    if existing:
        return True, existing, f"ffmpeg listo en: {existing}"
    FFMPEG_BIN_DIR.mkdir(parents=True, exist_ok=True)
    local_exe = FFMPEG_BIN_DIR / _ffmpeg_exe_name()
    errors: list[str] = []
    for label, url in _ffmpeg_download_candidates():
        suffix = ".zip" if url.lower().endswith(".zip") else ".tar.xz"
        archive_path = FFMPEG_BIN_DIR / f"_ffmpeg_download{suffix}"
        try:
            if progress_cb:
                progress_cb(2, f"Conectando con {label}...")
            _download_file_stream(url, archive_path, label, progress_cb=progress_cb)
            if progress_cb:
                progress_cb(88, "Extrayendo ffmpeg y ffprobe en tu perfil...")
            if _extract_ffmpeg_from_archive(archive_path, FFMPEG_BIN_DIR) and _verify_ffmpeg_binary(local_exe):
                _ensure_bin_in_path(FFMPEG_BIN_DIR)
                _CACHED_FFMPEG_DIR = str(FFMPEG_BIN_DIR)
                _FFMPEG_CHECKED = True
                if progress_cb:
                    progress_cb(100, f"ffmpeg instalado en: {FFMPEG_BIN_DIR}")
                return True, str(FFMPEG_BIN_DIR), f"ffmpeg instalado en: {FFMPEG_BIN_DIR}"
            errors.append(f"{label}: binario no válido tras extraer")
        except Exception as exc:
            errors.append(f"{label}: {str(exc)[:140]}")
        finally:
            try:
                archive_path.unlink(missing_ok=True)
            except Exception:
                pass
    if _install_ffmpeg_via_pip(FFMPEG_BIN_DIR, progress_cb=progress_cb):
        _ensure_bin_in_path(FFMPEG_BIN_DIR)
        _CACHED_FFMPEG_DIR = str(FFMPEG_BIN_DIR)
        _FFMPEG_CHECKED = True
        if progress_cb:
            progress_cb(100, f"ffmpeg instalado en: {FFMPEG_BIN_DIR}")
        return True, str(FFMPEG_BIN_DIR), f"ffmpeg instalado en: {FFMPEG_BIN_DIR}"
    detail = " | ".join(errors) if errors else "No se pudo descargar ffmpeg."
    return False, "", f"No se pudo instalar ffmpeg automáticamente ({detail})."


def _format_bytes_human(num_bytes: int | float | None) -> str:
    if not num_bytes or num_bytes <= 0:
        return ""
    val = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if val < 1024.0 or unit == "GB":
            return f"{int(val)} B" if unit == "B" else f"~{val:.1f} {unit}"
        val /= 1024.0
    return ""


def _resolution_badge(height: int) -> str:
    if height >= 4320:
        return "8K"
    if height >= 2160:
        return "4K"
    if height >= 1440:
        return "2K"
    if height >= 1080:
        return "Full HD"
    if height >= 720:
        return "HD"
    return ""


def _build_default_video_options(has_ffmpeg: bool) -> list[dict]:
    fmt_best = (
        "bestvideo+bestaudio[ext=m4a]/bestvideo+bestaudio/best"
        if has_ffmpeg
        else "best[ext=mp4]/best"
    )
    return [{
        "label": "Máxima calidad automática (MP4)" if has_ffmpeg else "Máxima calidad automática",
        "format_spec": fmt_best,
        "audio_codec": "",
        "audio_quality": "",
    }]


def _build_default_audio_options(has_ffmpeg: bool) -> list[dict]:
    if has_ffmpeg:
        return [
            {"label": "MP3 · Máxima calidad (VBR V0 ~256-320 kbps)", "format_spec": "bestaudio/best", "audio_codec": "mp3", "audio_quality": "0"},
            {"label": "MP3 · 320 kbps (Alta calidad)", "format_spec": "bestaudio/best", "audio_codec": "mp3", "audio_quality": "320"},
            {"label": "MP3 · 192 kbps (Equilibrado)", "format_spec": "bestaudio/best", "audio_codec": "mp3", "audio_quality": "192"},
            {"label": "MP3 · 128 kbps (Ligero)", "format_spec": "bestaudio/best", "audio_codec": "mp3", "audio_quality": "128"},
            {"label": "Original sin recodificar (máxima fidelidad)", "format_spec": "bestaudio/best", "audio_codec": "copy", "audio_quality": ""},
        ]
    return [{"label": "Audio original (mejor disponible)", "format_spec": "bestaudio/best", "audio_codec": "copy", "audio_quality": ""}]


# =============================================================================
#  HILOS DE TRABAJO
# =============================================================================

class SearchThread(QThread):
    finished_search = pyqtSignal(bool, dict, str, int, bool)

    def __init__(
        self,
        query: str,
        source: dict,
        limit: int = 40,
        use_cache: bool = True,
        request_id: int = 0,
        offset: int = 0,
        append: bool = False,
        yt_filter: str = "all",
        parent=None,
    ):
        super().__init__(parent)
        self.query = query
        self.source = source
        self.limit = 60 if int(limit or 0) <= 0 else int(limit)
        self.use_cache = use_cache
        self.request_id = request_id
        self.offset = max(0, int(offset))
        self.append = bool(append)
        self.yt_filter = str(yt_filter or "all").strip().lower()

    def run(self):
        if self.isInterruptionRequested():
            return
        try:
            payload = search_media(
                self.query,
                self.source,
                limit=self.limit,
                use_cache=self.use_cache,
                offset=self.offset,
                yt_filter=self.yt_filter,
            )
            if not self.isInterruptionRequested():
                self.finished_search.emit(True, payload, "", self.request_id, self.append)
        except Exception as exc:
            if not self.isInterruptionRequested():
                self.finished_search.emit(False, {}, str(exc), self.request_id, self.append)


class ChannelVideosThread(QThread):
    finished_channel = pyqtSignal(bool, dict, str, int, bool)

    def __init__(
        self,
        channel_url: str,
        limit: int = 40,
        offset: int = 0,
        is_music: bool = False,
        request_id: int = 0,
        append: bool = False,
        parent=None,
    ):
        super().__init__(parent)
        self.channel_url = channel_url
        self.limit = 40 if int(limit or 0) <= 0 else int(limit)
        self.offset = max(0, int(offset))
        self.is_music = bool(is_music)
        self.request_id = request_id
        self.append = bool(append)

    def run(self):
        if self.isInterruptionRequested():
            return
        try:
            payload = get_channel_videos(
                self.channel_url,
                limit=self.limit,
                offset=self.offset,
                is_music=self.is_music,
            )
            if not self.isInterruptionRequested():
                self.finished_channel.emit(True, payload, "", self.request_id, self.append)
        except Exception as exc:
            if not self.isInterruptionRequested():
                self.finished_channel.emit(False, {}, str(exc), self.request_id, self.append)


class RelatedVideosThread(QThread):
    related_ready = pyqtSignal(bool, list, dict, int)

    def __init__(self, item: dict, limit: int = 24, request_id: int = 0, parent=None):
        super().__init__(parent)
        self.item = item
        self.limit = max(6, int(limit))
        self.request_id = request_id

    def run(self):
        if self.isInterruptionRequested():
            return
        try:
            payload = get_related_videos(self.item, limit=self.limit)
            if not self.isInterruptionRequested():
                self.related_ready.emit(True, list(payload.get("items") or []), self.item, self.request_id)
        except Exception:
            if not self.isInterruptionRequested():
                self.related_ready.emit(False, [], self.item, self.request_id)


class NikiRecommendEngine:
    """Motor local estilo YouTube Music / Spotify: afinidad, hora del día, novedad y diversidad de artistas."""

    _STOP_WORDS = frozenset({
        "official", "video", "music", "audio", "lyrics", "lyric", "letra", "letras",
        "hd", "4k", "hq", "mv", "feat", "ft", "vs", "prod", "remix", "live", "en",
        "vivo", "clip", "videoclip", "topic", "vevo", "full", "album", "version",
        "ver", "edit", "radio", "extended", "acoustic", "acustico", "acústico",
        "el", "la", "los", "las", "de", "del", "y", "e", "o", "u", "con", "sin",
        "para", "por", "una", "uno", "unos", "unas", "al", "lo", "mi", "tu", "su",
        "que", "es", "no", "si", "sí", "se", "te", "me", "le", "un", "mas", "más",
        "the", "and", "for", "with", "from", "you", "your", "my", "in", "on", "of",
        "to", "a", "an", "is", "it", "this", "that", "new", "best", "top", "hits",
        "mix", "playlist", "song", "cancion", "canción", "oficial", "visualizer",
    })
    _IGNORE_ARTISTS = frozenset({
        "", "desconocido", "local", "música local", "video local", "canal",
        "youtube", "yt music", "deezer", "soundcloud", "itunes",
    })

    @staticmethod
    def clean_text(text: str) -> str:
        s = str(text or "").lower()
        s = re.sub(r"\([^)]*\)|\[[^\]]*\]|\{[^}]*\}", " ", s)
        s = re.sub(r"[|•·–—/:;,!¡?¿\"'`~^*+=]+", " ", s)
        s = re.sub(r"\s+", " ", s).strip()
        return s

    @classmethod
    def extract_tokens(cls, text: str) -> list[str]:
        cleaned = cls.clean_text(text)
        tokens: list[str] = []
        for tok in cleaned.split():
            if len(tok) < 3 or tok.isdigit() or tok in cls._STOP_WORDS:
                continue
            tokens.append(tok)
        return tokens

    @staticmethod
    def item_key(item: dict) -> str:
        return f"{item.get('platform', '')}:{item.get('id', '')}:{item.get('url', '')}".lower()

    @classmethod
    def normalize_sig(cls, item: dict) -> str:
        title = cls.clean_text(str(item.get("title") or ""))
        title = re.sub(r"\b(official|video|audio|lyrics|letra|hd|4k|mv|remaster|remastered)\b", "", title)
        title = re.sub(r"\s+", " ", title).strip()
        artist = cls.clean_text(str(item.get("artist") or ""))
        artist = re.sub(r"\b(topic|vevo|official|oficial)\b", "", artist).strip()
        if not title:
            return cls.item_key(item)
        return f"{title[:54]}|{artist[:26]}"

    @classmethod
    def time_vibe(cls, hour: int | None = None) -> tuple[str, str, str, str]:
        h = datetime.datetime.now().hour if hour is None else int(hour)
        if 5 <= h < 12:
            return ("Energía matutina", "morning indie pop upbeat feel good mix", "#D97706", "#92400E")
        if 12 <= h < 18:
            return ("Flow de tarde", "chill pop lofi electronic focus mix", "#0284C7", "#1E3A8A")
        if 18 <= h < 22:
            return ("Atardecer remix", "synthwave melodic indie sunset mix", "#BE185D", "#581C87")
        return ("Noche chill", "late night lofi ambient jazz chill mix", "#4338CA", "#1E1B4B")

    @classmethod
    def build_taste_profile(cls, history: list[dict], favorites: list[dict], subscriptions: list[dict]) -> dict:
        artist_scores: dict[str, float] = {}
        artist_display: dict[str, str] = {}
        keyword_scores: dict[str, float] = {}
        favorite_keys: set[str] = set()
        recent_sigs: set[str] = set()
        kind_counts = {"music": 0.0, "video": 0.0}

        for idx, it in enumerate(history[:120]):
            if not isinstance(it, dict):
                continue
            recency_w = max(0.28, 1.0 - (idx / 110.0))
            try:
                p_cnt = max(1, min(8, int(it.get("play_count") or 1)))
            except (TypeError, ValueError):
                p_cnt = 1
            weight = recency_w * (1.0 + math.log(p_cnt))

            k = str(it.get("kind") or "video").lower()
            kind_counts["music" if k == "music" else "video"] += weight

            if idx < 18:
                recent_sigs.add(cls.normalize_sig(it))

            raw_artist = str(it.get("artist") or "").strip()
            a_key = raw_artist.lower()
            if a_key not in cls._IGNORE_ARTISTS:
                artist_scores[a_key] = artist_scores.get(a_key, 0.0) + weight * 1.4
                artist_display.setdefault(a_key, raw_artist)

            for tok in cls.extract_tokens(str(it.get("title") or ""))[:6]:
                keyword_scores[tok] = keyword_scores.get(tok, 0.0) + weight * 0.65

        for it in favorites[:120]:
            if not isinstance(it, dict):
                continue
            favorite_keys.add(cls.item_key(it))
            k = str(it.get("kind") or "video").lower()
            kind_counts["music" if k == "music" else "video"] += 2.2
            raw_artist = str(it.get("artist") or "").strip()
            a_key = raw_artist.lower()
            if a_key not in cls._IGNORE_ARTISTS:
                artist_scores[a_key] = artist_scores.get(a_key, 0.0) + 3.5
                artist_display.setdefault(a_key, raw_artist)
            for tok in cls.extract_tokens(str(it.get("title") or ""))[:6]:
                keyword_scores[tok] = keyword_scores.get(tok, 0.0) + 1.4

        for sub in subscriptions[:40]:
            if not isinstance(sub, dict):
                continue
            raw_name = str(sub.get("name") or "").strip()
            a_key = raw_name.lower()
            if a_key not in cls._IGNORE_ARTISTS:
                artist_scores[a_key] = artist_scores.get(a_key, 0.0) + 2.4
                artist_display.setdefault(a_key, raw_name)

        top_artists = [
            artist_display[k]
            for k, _ in sorted(artist_scores.items(), key=lambda x: x[1], reverse=True)[:12]
        ]
        top_keywords = [
            k for k, _ in sorted(keyword_scores.items(), key=lambda x: x[1], reverse=True)[:14]
        ]
        dom_kind = "music" if kind_counts["music"] >= kind_counts["video"] else "video"
        return {
            "artist_scores": artist_scores,
            "artist_display": artist_display,
            "top_artists": top_artists,
            "keyword_scores": keyword_scores,
            "top_keywords": top_keywords,
            "favorite_keys": favorite_keys,
            "recent_sigs": recent_sigs,
            "dominant_kind": dom_kind,
            "time_vibe": cls.time_vibe(),
        }

    @classmethod
    def score_candidate(
        cls,
        item: dict,
        profile: dict,
        seed_item: dict | None,
        exclude_keys: set[str],
        exclude_sigs: set[str],
        rng: random.Random,
    ) -> float:
        key = cls.item_key(item)
        sig = cls.normalize_sig(item)
        score = 1.0 + rng.uniform(0.0, 1.8)

        artist_raw = str(item.get("artist") or "").strip().lower()
        artist_scores = profile.get("artist_scores") or {}
        if artist_raw in artist_scores:
            score += min(4.2, float(artist_scores[artist_raw]) * 0.75)

        kw_scores = profile.get("keyword_scores") or {}
        title_tokens = set(cls.extract_tokens(str(item.get("title") or "")))
        for tok in title_tokens:
            if tok in kw_scores:
                score += min(2.4, float(kw_scores[tok]) * 0.55)

        if seed_item is not None:
            seed_tokens = set(cls.extract_tokens(str(seed_item.get("title") or "")))
            overlap = len(title_tokens & seed_tokens)
            score += min(2.6, overlap * 0.85)
            seed_kind = str(seed_item.get("kind") or "").lower()
            item_kind = str(item.get("kind") or "").lower()
            if seed_kind and item_kind == seed_kind:
                score += 1.6
            seed_artist = str(seed_item.get("artist") or "").strip().lower()
            if seed_artist and artist_raw == seed_artist:
                score += 0.55
        else:
            dom_kind = str(profile.get("dominant_kind") or "music")
            if str(item.get("kind") or "").lower() == dom_kind:
                score += 0.8

        fav_keys = profile.get("favorite_keys") or set()
        if key in fav_keys:
            score += 0.9

        recent_sigs = profile.get("recent_sigs") or set()
        if sig not in recent_sigs:
            score += 1.45  # bono de descubrimiento / sorpresa
        else:
            score -= 0.7

        try:
            dur = int(item.get("duration") or 0)
        except (TypeError, ValueError):
            dur = 0
        if 90 <= dur <= 480:
            score += 0.45
        elif dur > 3600:
            score -= 0.8
        if item.get("is_live"):
            score -= 1.2
        if item.get("is_playlist"):
            score -= 100.0
        if key in exclude_keys or sig in exclude_sigs:
            score -= 50.0
        return score

    @classmethod
    def rank_and_diversify(
        cls,
        candidates: list[dict],
        profile: dict,
        seed_item: dict | None = None,
        exclude_keys: set[str] | None = None,
        exclude_sigs: set[str] | None = None,
        limit: int = 24,
        last_artist: str = "",
        rng: random.Random | None = None,
    ) -> list[dict]:
        ex_keys = set(exclude_keys or set())
        ex_sigs = set(exclude_sigs or set())
        use_rng = rng or random.SystemRandom()

        unique: list[tuple[float, dict, str, str]] = []
        seen_k = set(ex_keys)
        seen_s = set(ex_sigs)
        for it in candidates:
            if not isinstance(it, dict) or it.get("is_playlist"):
                continue
            url = str(it.get("url") or "").strip()
            local_p = str(it.get("local_path") or "").strip()
            if not url and not local_p:
                continue
            k = cls.item_key(it)
            s = cls.normalize_sig(it)
            if k in seen_k or s in seen_s:
                continue
            seen_k.add(k)
            seen_s.add(s)
            sc = cls.score_candidate(it, profile, seed_item, ex_keys, ex_sigs, use_rng)
            artist_low = str(it.get("artist") or "").strip().lower()
            unique.append((sc, it, artist_low, s))

        unique.sort(key=lambda x: x[0], reverse=True)
        pool = list(unique)
        result: list[dict] = []
        prev_artist = (last_artist or "").strip().lower()

        while pool and len(result) < limit:
            picked_idx = -1
            for i, (_sc, _it, a_low, _sig) in enumerate(pool):
                if not prev_artist or a_low != prev_artist or a_low in cls._IGNORE_ARTISTS:
                    picked_idx = i
                    break
            if picked_idx < 0:
                picked_idx = 0
            _sc, chosen, a_low, _sig = pool.pop(picked_idx)
            result.append(chosen)
            prev_artist = a_low
        return result

    @classmethod
    def build_remix_queries(
        cls,
        profile: dict,
        mode: str = "daily",
        seed_item: dict | None = None,
        artist_name: str = "",
        rng: random.Random | None = None,
    ) -> list[tuple[str, str]]:
        use_rng = rng or random.SystemRandom()
        artists = list(profile.get("top_artists") or [])
        keywords = list(profile.get("top_keywords") or [])
        dom_kind = str(profile.get("dominant_kind") or "music")
        _vlabel, vibe_query, _c1, _c2 = profile.get("time_vibe") or cls.time_vibe()
        genre_pool = [g["query"] for g in HOME_GENRES]
        queries: list[tuple[str, str]] = []

        if mode == "artist":
            target = (artist_name or str((seed_item or {}).get("artist") or "")).strip()
            if target:
                queries.append((f"{target} mix", dom_kind))
                queries.append((f"{target} similar artists radio", dom_kind))
                queries.append((f"{target} acoustic live remix", dom_kind))
            if keywords:
                queries.append((f"{target} {use_rng.choice(keywords)}".strip(), dom_kind))
        elif mode == "autoplay":
            if seed_item is not None:
                s_artist = str(seed_item.get("artist") or "").strip()
                s_kind = str(seed_item.get("kind") or dom_kind).lower()
                s_toks = cls.extract_tokens(str(seed_item.get("title") or ""))[:3]
                if s_artist.lower() not in cls._IGNORE_ARTISTS and s_toks:
                    queries.append((f"{s_artist} {' '.join(s_toks[:2])}", s_kind))
                if s_artist.lower() not in cls._IGNORE_ARTISTS:
                    queries.append((f"{s_artist} radio mix", s_kind))
                if s_toks:
                    queries.append((f"{' '.join(s_toks)} similar", s_kind))
            if artists:
                queries.append((f"{use_rng.choice(artists)} mix", dom_kind))
            queries.append((vibe_query, "music"))
        elif mode == "surprise":
            if len(artists) >= 2:
                a1, a2 = use_rng.sample(artists[:min(8, len(artists))], 2)
                queries.append((f"{a1} {a2} mix", "music"))
            if artists:
                a = use_rng.choice(artists[:min(6, len(artists))])
                g = use_rng.choice(HOME_GENRES)["title"]
                queries.append((f"{a} {g} remix", "music"))
            queries.append((use_rng.choice(genre_pool), "music"))
            queries.append((vibe_query, "music"))
        elif mode == "discover":
            if artists:
                sample_a = use_rng.sample(artists, min(2, len(artists)))
                for a in sample_a:
                    queries.append((f"artists like {a}", dom_kind))
            if keywords:
                sample_k = use_rng.sample(keywords, min(2, len(keywords)))
                queries.append((f"{' '.join(sample_k)} indie mix", dom_kind))
            queries.append((use_rng.choice(genre_pool), "music"))
        elif mode == "vibe":
            queries.append((vibe_query, "music"))
            if artists:
                queries.append((f"{use_rng.choice(artists[:min(5, len(artists))])} chill mix", "music"))
            queries.append((use_rng.choice(genre_pool), "music"))
        else:  # "daily"
            if artists:
                a = artists[0]
                queries.append((f"{a} best songs mix", dom_kind))
            if len(artists) >= 2:
                a2 = use_rng.choice(artists[1:min(6, len(artists))])
                queries.append((f"{a2} mix", dom_kind))
            if keywords:
                queries.append((f"{' '.join(keywords[:2])} mix", dom_kind))
            queries.append((vibe_query, "music"))
            queries.append((use_rng.choice(genre_pool), "music"))

        deduped: list[tuple[str, str]] = []
        seen_q: set[str] = set()
        for q, k in queries:
            clean_q = q.strip()
            low_q = clean_q.lower()
            if clean_q and low_q not in seen_q:
                seen_q.add(low_q)
                deduped.append((clean_q, "music" if k == "music" else "video"))
        return deduped

    @classmethod
    def build_home_mix_cards(
        cls,
        history: list[dict],
        favorites: list[dict],
        subscriptions: list[dict],
    ) -> list[dict]:
        profile = cls.build_taste_profile(history, favorites, subscriptions)
        artists = profile["top_artists"]
        vibe_title, _vibe_q, vc1, vc2 = profile["time_vibe"]
        top_a = artists[0] if artists else ""

        daily_sub = (
            f"Con {', '.join(artists[:2])} y afines"
            if len(artists) >= 2
            else (f"Inspirado en {top_a}" if top_a else "Combinación fresca para ti")
        )
        disc_sub = (
            f"Joyas nuevas similares a {top_a}"
            if top_a
            else "Explora sonidos fuera de tu rutina"
        )
        fav_sub = (
            f"Tus {len(favorites)} favoritos + remixes"
            if favorites
            else "Mezcla con pistas recomendadas"
        )
        artist_title = f"Sesión {top_a}" if top_a else "Radio destacada"
        artist_sub = (
            f"Lo mejor y similares de {top_a}"
            if top_a
            else "Continuidad inteligente sin pausa"
        )
        cards = [
            {
                "mode": "daily",
                "tag": "∞ MIX DIARIO",
                "motif": "vinyl",
                "title": "Mix Diario",
                "subtitle": daily_sub,
                "icon": "sparkle",
                "accent": "#60A5FA",
                "c1": "#1D4ED8",
                "c2": "#4C1D95",
                "artist_name": top_a,
            },
            {
                "mode": "surprise",
                "tag": "★ REMIX IA",
                "motif": "wave",
                "title": "Remix Sorpresa",
                "subtitle": "Cruza tus gustos con giros nuevos",
                "icon": "shuffle",
                "accent": "#FF6EB4",
                "c1": "#BE185D",
                "c2": "#6B21A8",
                "artist_name": "",
            },
            {
                "mode": "discover",
                "tag": "✦ NUEVOS",
                "motif": "bars",
                "title": "Descubrimiento",
                "subtitle": disc_sub,
                "icon": "headphones",
                "accent": "#34D399",
                "c1": "#047857",
                "c2": "#0E7490",
                "artist_name": top_a,
            },
            {
                "mode": "vibe",
                "tag": "◐ AHORA",
                "motif": "wave",
                "title": vibe_title,
                "subtitle": "Sintonizado con esta hora del día",
                "icon": "graphic_eq",
                "accent": "#38BDF8",
                "c1": vc1,
                "c2": vc2,
                "artist_name": "",
            },
            {
                "mode": "favorites",
                "tag": "♥ ARCHIVO",
                "motif": "vinyl",
                "title": "Favoritos Remix",
                "subtitle": fav_sub,
                "icon": "heart",
                "accent": "#FB7185",
                "c1": "#9F1239",
                "c2": "#4C1D95",
                "artist_name": "",
            },
            {
                "mode": "artist",
                "tag": "♛ ARTISTA #1",
                "motif": "bars",
                "title": artist_title,
                "subtitle": artist_sub,
                "icon": "music_note",
                "accent": "#FBBF24",
                "c1": "#B45309",
                "c2": "#7C2D12",
                "artist_name": top_a,
            },
        ]
        return cards


class AutoMixRadioThread(QThread):
    """Genera una cola infinita de remixes y relacionados combinando historial, semilla y múltiples fuentes."""
    mix_ready = pyqtSignal(bool, list, str, int, bool)

    def __init__(
        self,
        seed_item: dict | None,
        queries: list[tuple[str, str]],
        sources: list[dict],
        profile: dict,
        exclude_keys: set[str],
        exclude_sigs: set[str],
        mode: str = "autoplay",
        mode_label: str = "Radio infinita",
        last_artist: str = "",
        limit: int = 18,
        request_id: int = 0,
        play_immediately: bool = False,
        parent=None,
    ):
        super().__init__(parent)
        self.seed_item = dict(seed_item) if isinstance(seed_item, dict) else None
        self.queries = list(queries)
        self.sources = [dict(s) for s in sources]
        self.profile = profile
        self.exclude_keys = set(exclude_keys)
        self.exclude_sigs = set(exclude_sigs)
        self.mode = mode
        self.mode_label = mode_label
        self.last_artist = last_artist
        self.limit = max(6, int(limit))
        self.request_id = request_id
        self.play_immediately = bool(play_immediately)

    def _pick_source_for_kind(self, kind_pref: str) -> dict:
        if not self.sources:
            return DEFAULT_SOURCES[0]
        order = (
            ("yt_music", "youtube", "deezer", "soundcloud", "itunes")
            if kind_pref == "music"
            else ("youtube", "yt_music", "dailymotion", "peertube")
        )
        for target_id in order:
            for src in self.sources:
                if str(src.get("id") or "").lower() == target_id:
                    return src
        return self.sources[0]

    def run(self):
        if self.isInterruptionRequested():
            return
        candidates: list[dict] = []
        rng = random.SystemRandom()

        if (
            self.seed_item is not None
            and self.mode in ("autoplay", "artist")
            and not str(self.seed_item.get("local_path") or "").strip()
            and str(self.seed_item.get("url") or "").startswith(("http://", "https://"))
        ):
            try:
                rel_payload = get_related_videos(self.seed_item, limit=24)
                candidates.extend(list(rel_payload.get("items") or []))
            except Exception:
                pass

        max_queries = 3 if self.mode in ("daily", "surprise", "discover") else 2
        for q_text, kind_pref in self.queries[:max_queries]:
            if self.isInterruptionRequested():
                return
            src = self._pick_source_for_kind(kind_pref)
            try:
                payload = search_media(q_text, src, limit=18, use_cache=True, offset=0)
                candidates.extend(list(payload.get("items") or []))
            except Exception:
                pass
            if len(candidates) >= 30 and self.mode == "autoplay":
                break

        if not candidates and not self.isInterruptionRequested():
            fallback_src = self._pick_source_for_kind("music")
            fallback_q = rng.choice([g["query"] for g in HOME_GENRES])
            try:
                payload = search_media(fallback_q, fallback_src, limit=20, use_cache=True, offset=0)
                candidates.extend(list(payload.get("items") or []))
            except Exception:
                pass

        if self.isInterruptionRequested():
            return

        ranked = NikiRecommendEngine.rank_and_diversify(
            candidates,
            self.profile,
            seed_item=self.seed_item,
            exclude_keys=self.exclude_keys,
            exclude_sigs=self.exclude_sigs,
            limit=self.limit,
            last_artist=self.last_artist,
            rng=rng,
        )
        # Si todo coincidió con excluidos (historial pequeño), relajamos solo el filtro de firma
        if not ranked and candidates:
            ranked = NikiRecommendEngine.rank_and_diversify(
                candidates,
                self.profile,
                seed_item=self.seed_item,
                exclude_keys=self.exclude_keys,
                exclude_sigs=set(),
                limit=self.limit,
                last_artist=self.last_artist,
                rng=rng,
            )
        if not self.isInterruptionRequested():
            self.mix_ready.emit(bool(ranked), ranked, self.mode_label, self.request_id, self.play_immediately)


class HomeMixCard(QFrame):
    """Tarjeta editorial oscura de Mix/Remix con glow radial, motivo vectorial (vinilo/ondas/eq) y botón Play al hover."""
    clicked = pyqtSignal(dict)

    def __init__(self, spec: dict, parent=None):
        super().__init__(parent)
        self.spec = dict(spec or {})
        self._hovered = False
        self._accent = str(self.spec.get("accent") or self.spec.get("c1") or "#FF6EB4")
        self._c1 = str(self.spec.get("c1") or "#0B57D0")
        self._c2 = str(self.spec.get("c2") or "#4F378B")
        self._motif = str(self.spec.get("motif") or "wave")
        self._icon_name = str(self.spec.get("icon") or "sparkle")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setFixedHeight(112)

    def enterEvent(self, event):
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit(self.spec)
        super().mouseReleaseEvent(event)

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        w, h = rect.width(), rect.height()
        path = QPainterPath()
        path.addRoundedRect(rect, 20.0, 20.0)

        accent = QColor(self._accent)
        c1 = QColor(self._c1)
        c2 = QColor(self._c2)

        base = QLinearGradient(0.0, 0.0, w, h)
        base.setColorAt(0.0, QColor("#12121A" if self._hovered else "#0D0D13"))
        base.setColorAt(1.0, QColor("#08080C"))
        painter.fillPath(path, base)

        painter.save()
        painter.setClipPath(path)

        orb = QRadialGradient(w * 0.88, h * 0.45, w * 0.72)
        oc1 = QColor(c1)
        oc1.setAlpha(155 if self._hovered else 112)
        oc2 = QColor(c2)
        oc2.setAlpha(72 if self._hovered else 42)
        orb.setColorAt(0.0, oc1)
        orb.setColorAt(0.52, oc2)
        orb.setColorAt(1.0, QColor(0, 0, 0, 0))
        painter.fillRect(rect, orb)

        sheen = QLinearGradient(0.0, 0.0, 0.0, h * 0.5)
        sheen.setColorAt(0.0, QColor(255, 255, 255, 24 if self._hovered else 14))
        sheen.setColorAt(1.0, QColor(255, 255, 255, 0))
        painter.fillRect(rect, sheen)

        # Motivo vectorial sutil en la derecha
        if self._motif == "vinyl":
            vx, vy = w - 28.0, h * 0.54
            for rad, alpha in ((48.0, 44), (36.0, 56), (24.0, 74)):
                vc = QColor(accent)
                vc.setAlpha(alpha + (28 if self._hovered else 0))
                painter.setPen(QPen(vc, 1.3))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawEllipse(QRectF(vx - rad, vy - rad, rad * 2.0, rad * 2.0))
            lbl_c = QColor(c1)
            lbl_c.setAlpha(205)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(lbl_c)
            painter.drawEllipse(QRectF(vx - 13.0, vy - 13.0, 26.0, 26.0))
            painter.setBrush(QColor("#0A0A0F"))
            painter.drawEllipse(QRectF(vx - 3.5, vy - 3.5, 7.0, 7.0))
        elif self._motif == "bars":
            heights = (16, 30, 46, 26, 52, 34, 20)
            bx0 = w - 82.0
            by_mid = h * 0.56
            painter.setPen(Qt.PenStyle.NoPen)
            for idx, bh in enumerate(heights):
                bc = QColor(accent)
                bc.setAlpha(95 + (idx % 3) * 28 + (30 if self._hovered else 0))
                painter.setBrush(bc)
                painter.drawRoundedRect(QRectF(bx0 + idx * 9.5, by_mid - bh * 0.5, 5.2, float(bh)), 2.6, 2.6)
        else:
            for layer, (amp, phase, alpha) in enumerate(((16.0, 0.0, 82), (24.0, 1.2, 52))):
                wp = QPainterPath()
                start_x = w * 0.42
                for step in range(0, 28):
                    t = step / 27.0
                    px = start_x + t * (w - start_x + 12.0)
                    py = h * 0.58 + math.sin(t * math.pi * 2.6 + phase) * amp * (0.4 + 0.6 * t)
                    if step == 0:
                        wp.moveTo(px, py)
                    else:
                        wp.lineTo(px, py)
                wc = QColor(accent)
                wc.setAlpha(alpha + (38 if self._hovered else 0))
                painter.setPen(QPen(wc, 2.0 - layer * 0.5))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawPath(wp)
        painter.restore()

        rim = QColor(accent)
        rim.setAlpha(185 if self._hovered else 58)
        painter.setPen(QPen(rim, 1.0))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawPath(path)

        tag_txt = str(self.spec.get("tag") or "∞ MIX")
        k_font = QFont(painter.font())
        k_font.setPointSize(7)
        k_font.setBold(True)
        painter.setFont(k_font)
        painter.setPen(accent)
        painter.drawText(QRectF(18.0, 18.0, w - 76.0, 16.0), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, tag_txt)

        t_font = QFont(painter.font())
        t_font.setPointSize(13)
        t_font.setBold(True)
        painter.setFont(t_font)
        painter.setPen(QColor("#FFFFFF"))
        title_txt = QFontMetrics(t_font).elidedText(str(self.spec.get("title") or "Mix"), Qt.TextElideMode.ElideRight, max(60, int(w - 86)))
        painter.drawText(QRectF(18.0, 38.0, w - 86.0, 28.0), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, title_txt)

        s_font = QFont(painter.font())
        s_font.setPointSize(8)
        s_font.setBold(False)
        painter.setFont(s_font)
        painter.setPen(QColor(228, 232, 240, 210))
        max_text_w = max(60, int(w - 102))
        sub_txt = QFontMetrics(s_font).elidedText(str(self.spec.get("subtitle") or ""), Qt.TextElideMode.ElideRight, max_text_w)
        painter.drawText(QRectF(18.0, 68.0, float(max_text_w), 24.0), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, sub_txt)

        if self._hovered:
            btn_r = QRectF(w - 50.0, h * 0.5 - 18.0, 36.0, 36.0)
            painter.setPen(QPen(QColor(10, 10, 15, 190), 1.5))
            painter.setBrush(accent)
            painter.drawEllipse(btn_r)
            p_ic = render_svg_pixmap("play", "#0A0A0F", 18)
            painter.drawPixmap(int(btn_r.x() + 10), int(btn_r.y() + 9), p_ic)
        painter.end()


class ResolveStreamThread(QThread):
    stream_ready = pyqtSignal(bool, str, str, str, str, str, dict, str, int)

    def __init__(
        self,
        item: dict,
        ffmpeg_dir: str | None,
        quality_mode: str = "1080p",
        request_id: int = 0,
        allow_slave_audio: bool = False,
        parent=None,
    ):
        super().__init__(parent)
        self.item = item
        self.ffmpeg_dir = ffmpeg_dir
        self.quality_mode = quality_mode
        self.request_id = request_id
        self.allow_slave_audio = bool(allow_slave_audio)

    def run(self):
        if self.isInterruptionRequested():
            return
        try:
            if self.allow_slave_audio:
                video_url, audio_url, kind, title, actual_label = resolve_playable_stream_pair(
                    self.item,
                    ffmpeg_dir=self.ffmpeg_dir,
                    quality_mode=self.quality_mode,
                    use_cache=True,
                    allow_slave_audio=True,
                )
                if not self.isInterruptionRequested():
                    self.stream_ready.emit(True, video_url, audio_url, kind, title, actual_label, self.item, "", self.request_id)
            else:
                stream_url, kind, title = resolve_playable_stream(
                    self.item,
                    ffmpeg_dir=self.ffmpeg_dir,
                    quality_mode=self.quality_mode,
                    use_cache=True,
                )
                if not self.isInterruptionRequested():
                    shown = "Audio" if kind == "music" else str(self.quality_mode).upper()
                    self.stream_ready.emit(True, stream_url, "", kind, title, shown, self.item, "", self.request_id)
        except Exception as exc:
            if not self.isInterruptionRequested():
                self.stream_ready.emit(False, "", "", "", "", "", self.item, str(exc), self.request_id)


class StreamQualitiesThread(QThread):
    qualities_ready = pyqtSignal(int, list)

    def __init__(self, item: dict, request_id: int = 0, parent=None):
        super().__init__(parent)
        self.item = item
        self.request_id = request_id

    def run(self):
        if self.isInterruptionRequested():
            return
        try:
            opts = get_available_stream_qualities(self.item)
            if not self.isInterruptionRequested():
                self.qualities_ready.emit(self.request_id, opts if isinstance(opts, list) else [])
        except Exception:
            if not self.isInterruptionRequested():
                self.qualities_ready.emit(self.request_id, [])


class FfmpegInstallThread(QThread):
    progress_updated = pyqtSignal(int, str)
    finished_result = pyqtSignal(bool, str, str)

    def run(self):
        ok, ffmpeg_dir, msg = install_ffmpeg_persistent(progress_cb=self.progress_updated.emit)
        self.finished_result.emit(ok, ffmpeg_dir, msg)


class MediaFormatsThread(QThread):
    formats_ready = pyqtSignal(bool, dict, str)

    def __init__(self, url: str, ffmpeg_dir: str | None, parent=None):
        super().__init__(parent)
        self.url = url.strip()
        self.ffmpeg_dir = ffmpeg_dir

    def run(self):
        if self.isInterruptionRequested():
            return
        has_ffmpeg = bool(self.ffmpeg_dir)
        fallback_payload = {
            "url": self.url,
            "title": "",
            "video_options": _build_default_video_options(has_ffmpeg),
            "audio_options": _build_default_audio_options(has_ffmpeg),
            "video_count": 0,
            "audio_count": 0,
        }
        if not ensure_ytdlp_installed():
            self.formats_ready.emit(False, fallback_payload, "No se pudo cargar yt-dlp. Se usarán opciones automáticas.")
            return
        import yt_dlp

        ydl_opts: dict = {
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
            "nocolor": True,
            "skip_download": True,
            "cachedir": str(_NIKI_YTDLP_CACHE_DIR),
            "socket_timeout": 12,
            "extractor_args": {"youtube": {"skip": ["translated_subs", "dash", "hls"]}},
            "logger": _YtDlpSilentLogger(),
        }
        if self.ffmpeg_dir:
            ydl_opts["ffmpeg_location"] = self.ffmpeg_dir
        is_yt = "youtu" in self.url.lower()
        try:
            info = extract_ytdlp_info_resilient(
                self.url,
                ydl_opts,
                download=False,
                is_cancelled_fn=self.isInterruptionRequested,
                allow_auto_update=True,
            )
        except Exception as exc:
            err = str(exc)
            if "drm" in err.lower() or "spotify" in self.url.lower():
                msg = "Contenido protegido con DRM; no hay lista de descargas disponible."
            elif is_yt and (is_ytdlp_bot_error(exc) or "verificación anti-bot" in err.lower()):
                msg = _build_bot_error_message()
                _set_cached_bot_error(self.url, msg)
            else:
                msg = f"No se pudieron listar calidades ({err[:95]}). Se usará selección automática."
            self.formats_ready.emit(False, fallback_payload, msg)
            return
        if self.isInterruptionRequested():
            return
        if isinstance(info, dict) and isinstance(info.get("entries"), list) and info["entries"]:
            info = info["entries"][0]

        if not isinstance(info, dict):
            self.formats_ready.emit(False, fallback_payload, "Sin datos de formatos; se usará modo automático.")
            return

        title = str(info.get("title") or "").strip()
        formats = info.get("formats") or []
        best_audio_size = 0
        audio_buckets: dict[tuple[str, int], dict] = {}
        video_buckets: dict[tuple[int, int], dict] = {}

        for f in formats:
            if not isinstance(f, dict):
                continue
            fid = str(f.get("format_id") or "").strip()
            ext = str(f.get("ext") or "").lower()
            proto = str(f.get("protocol") or "").lower()
            vcodec = str(f.get("vcodec") or "none").lower()
            acodec = str(f.get("acodec") or "none").lower()
            if not fid or ext == "mhtml" or vcodec == "images" or proto == "mhtml":
                continue
            try:
                fsize = int(f.get("filesize") or f.get("filesize_approx") or 0)
            except (TypeError, ValueError):
                fsize = 0

            if vcodec == "none" and acodec != "none":
                if fsize > best_audio_size:
                    best_audio_size = fsize
                try:
                    abr = int(round(float(f.get("abr") or f.get("tbr") or 0)))
                except (TypeError, ValueError):
                    abr = 0
                ext_label = "Opus/WebM" if ext == "webm" else ext.upper()
                abr_bucket = int(round(abr / 8.0) * 8) if abr > 0 else 0
                key_a = (ext_label, abr_bucket)
                score_a = (1 if fsize > 0 else 0, abr, fsize)
                prev_a = audio_buckets.get(key_a)
                if prev_a is None or score_a > prev_a["score"]:
                    audio_buckets[key_a] = {"score": score_a, "fid": fid, "ext_label": ext_label, "abr": abr, "size": fsize}

            if vcodec != "none":
                try:
                    height = int(f.get("height") or 0)
                except (TypeError, ValueError):
                    height = 0
                if height <= 0 or (not has_ffmpeg and acodec == "none"):
                    continue
                try:
                    fps = int(round(float(f.get("fps") or 0)))
                except (TypeError, ValueError):
                    fps = 0
                fps_bucket = fps if fps >= 48 else 0
                try:
                    tbr = float(f.get("tbr") or f.get("vbr") or 0)
                except (TypeError, ValueError):
                    tbr = 0.0
                is_mp4 = 1 if ext == "mp4" else 0
                is_avc = 1 if ("avc" in vcodec or "h264" in vcodec) else 0
                has_muxed_audio = 1 if acodec != "none" else 0
                key_v = (height, fps_bucket)
                score_v = (
                    is_mp4 if not has_ffmpeg else 0,
                    is_avc,
                    is_mp4,
                    has_muxed_audio if not has_ffmpeg else 0,
                    tbr,
                    fsize,
                )
                prev_v = video_buckets.get(key_v)
                if prev_v is None or score_v > prev_v["score"]:
                    video_buckets[key_v] = {
                        "score": score_v,
                        "fid": fid,
                        "height": height,
                        "fps": fps,
                        "ext": ext,
                        "has_audio": acodec != "none",
                        "size": fsize,
                    }

        video_options = _build_default_video_options(has_ffmpeg)
        sorted_videos = sorted(
            video_buckets.values(),
            key=lambda x: (x["height"], x["fps"] if x["fps"] >= 48 else 0),
            reverse=True,
        )
        for v in sorted_videos:
            h = v["height"]
            tag = _resolution_badge(h)
            parts = [f"{h}p ({tag})" if tag else f"{h}p"]
            if v["fps"] >= 48:
                parts.append(f"{v['fps']}fps")
            est_size = v["size"]
            if est_size > 0 and not v["has_audio"] and best_audio_size > 0:
                est_size += best_audio_size
            size_txt = _format_bytes_human(est_size)
            if size_txt:
                parts.append(size_txt)
            parts.append("MP4" if has_ffmpeg else v["ext"].upper())
            if v["has_audio"]:
                fmt_spec = f"{v['fid']}/best[height<={h}]/best"
            elif has_ffmpeg:
                fmt_spec = f"{v['fid']}+bestaudio[ext=m4a]/{v['fid']}+bestaudio/bestvideo[height<={h}]+bestaudio/best[height<={h}]/best"
            else:
                fmt_spec = f"best[height<={h}][ext=mp4]/best[height<={h}]/best"
            video_options.append({"label": " · ".join(parts), "format_spec": fmt_spec, "audio_codec": "", "audio_quality": ""})

        audio_options = _build_default_audio_options(has_ffmpeg)
        sorted_audios = sorted(audio_buckets.values(), key=lambda x: (x["abr"], x["size"]), reverse=True)
        for a in sorted_audios[:8]:
            parts = [a["ext_label"]]
            if a["abr"] > 0:
                parts.append(f"{a['abr']} kbps")
            size_txt = _format_bytes_human(a["size"])
            if size_txt:
                parts.append(size_txt)
            parts.append("original sin recodificar")
            audio_options.append({"label": " · ".join(parts), "format_spec": f"{a['fid']}/bestaudio/best", "audio_codec": "copy", "audio_quality": ""})

        if not self.isInterruptionRequested():
            self.formats_ready.emit(
                True,
                {
                    "url": self.url,
                    "title": title,
                    "video_options": video_options,
                    "audio_options": audio_options,
                    "video_count": len(sorted_videos),
                    "audio_count": min(len(sorted_audios), 8),
                    "raw_info": info,
                },
                f"{len(sorted_videos)} resoluciones de video y {min(len(sorted_audios), 8)} pistas de audio detectadas.",
            )


class MediaDownloadThread(QThread):
    progress_updated = pyqtSignal(int, str)
    download_finished = pyqtSignal(bool, str, str)

    def __init__(
        self,
        url: str,
        title: str,
        mode: str,
        out_dir: Path,
        parent=None,
        format_spec: str = "",
        audio_codec: str = "mp3",
        audio_quality: str = "0",
        item_meta: dict | None = None,
        cached_info: dict | None = None,
    ):
        super().__init__(parent)
        self.url = url.strip()
        self.title = title.strip() or "media"
        self.mode = mode
        self.out_dir = out_dir
        self.format_spec = format_spec.strip()
        self.audio_codec = (audio_codec or "mp3").strip().lower()
        self.audio_quality = str(audio_quality or "0").strip()
        self.item_meta = dict(item_meta) if isinstance(item_meta, dict) else {"title": self.title, "url": self.url}
        self.cached_info = cached_info if isinstance(cached_info, dict) else None
        self._last_filepath = ""
        self._last_emit_ts = 0.0
        self._last_emit_pct = -1

    def _hook(self, d: dict):
        status = d.get("status")
        if status == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            downloaded = d.get("downloaded_bytes") or 0
            pct = max(0, min(99, int(downloaded * 100 / total))) if total > 0 else 0
            now = time.monotonic()
            if pct != self._last_emit_pct and (now - self._last_emit_ts) < 0.12 and pct < 98:
                return
            if pct == self._last_emit_pct and (now - self._last_emit_ts) < 0.25:
                return
            self._last_emit_ts = now
            self._last_emit_pct = pct
            speed = d.get("speed") or 0
            eta = d.get("eta")
            parts: list[str] = []
            if total > 0:
                parts.append(f"{downloaded / 1048576:.1f} / {total / 1048576:.1f} MB")
            elif downloaded > 0:
                parts.append(f"{downloaded / 1048576:.1f} MB")
            if speed > 0:
                parts.append(f"{speed / 1048576:.1f} MB/s")
            if isinstance(eta, (int, float)) and 0 < eta < 36000:
                m, s = divmod(int(eta), 60)
                parts.append(f"ETA {m}:{s:02d}")
            detail = " · ".join(parts) if parts else "Descargando..."
            self.progress_updated.emit(pct, detail)
        elif status == "finished":
            fp = d.get("filename") or ""
            if fp:
                self._last_filepath = fp
            self._last_emit_ts = time.monotonic()
            self._last_emit_pct = 99
            self.progress_updated.emit(99, "Procesando archivo final...")

    def _pp_hook(self, d: dict):
        if d.get("status") == "finished":
            info = d.get("info_dict") or {}
            fp = info.get("filepath") or ""
            if fp:
                self._last_filepath = fp

    def run(self):
        self.out_dir.mkdir(parents=True, exist_ok=True)
        ffmpeg_dir = find_ffmpeg_dir()
        if not ffmpeg_dir:
            ok_ff, installed_dir, _msg = install_ffmpeg_persistent(progress_cb=self.progress_updated.emit)
            if ok_ff:
                ffmpeg_dir = installed_dir

        if not ensure_ytdlp_installed(progress_cb=self.progress_updated.emit):
            self.download_finished.emit(False, "No se pudo instalar yt-dlp. Revisa tu conexión a internet.", "")
            return

        import yt_dlp

        outtmpl = str(self.out_dir / "%(title).140s [%(id)s].%(ext)s")
        ydl_opts: dict = {
            "outtmpl": outtmpl,
            "noplaylist": True,
            "windowsfilenames": True,
            "quiet": True,
            "no_warnings": True,
            "nocolor": True,
            "cachedir": str(_NIKI_YTDLP_CACHE_DIR),
            "socket_timeout": 15,
            "retries": 3,
            "fragment_retries": 3,
            "buffersize": 65536,
            "http_chunk_size": 10 * 1024 * 1024,
            "concurrent_fragment_downloads": 8,
            "extractor_args": {"youtube": {"skip": ["translated_subs"]}},
            "progress_hooks": [self._hook],
            "postprocessor_hooks": [self._pp_hook],
            "logger": _YtDlpSilentLogger(),
        }
        if ffmpeg_dir:
            ydl_opts["ffmpeg_location"] = ffmpeg_dir
        deno_path, _ = _deps_locate_binary("deno", min_bytes=1_000_000, include_system=True)
        if deno_path is not None:
            ydl_opts["js_runtimes"] = {"deno": {"path": str(deno_path)}}
        apply_ytdlp_auth_opts(ydl_opts)

        if self.mode == "audio":
            ydl_opts["format"] = self.format_spec or "bestaudio/best"
            if ffmpeg_dir and self.audio_codec != "copy":
                ydl_opts["postprocessors"] = [
                    {
                        "key": "FFmpegExtractAudio",
                        "preferredcodec": self.audio_codec or "mp3",
                        "preferredquality": self.audio_quality or "0",
                    }
                ]
        else:
            if self.format_spec:
                ydl_opts["format"] = self.format_spec
                if ffmpeg_dir:
                    ydl_opts["merge_output_format"] = "mp4"
            elif ffmpeg_dir:
                ydl_opts["format"] = "bestvideo+bestaudio[ext=m4a]/bestvideo+bestaudio/best"
                ydl_opts["merge_output_format"] = "mp4"
            else:
                ydl_opts["format"] = "best[ext=mp4]/best"

        self.progress_updated.emit(2, "Iniciando descarga rápida...")
        is_yt = "youtu" in self.url.lower()
        self._last_filepath = ""
        info = None

        if self.cached_info is not None and not self.isInterruptionRequested():
            try:
                fast_opts = dict(ydl_opts)
                fast_info = copy.deepcopy(self.cached_info)
                with yt_dlp.YoutubeDL(fast_opts) as ydl:
                    info = ydl.process_ie_result(fast_info, download=True)
                if self.isInterruptionRequested():
                    return
                if not self._last_filepath and isinstance(info, dict):
                    entry = info["entries"][0] if (isinstance(info.get("entries"), list) and info["entries"]) else info
                    try:
                        with yt_dlp.YoutubeDL(fast_opts) as ydl:
                            self._last_filepath = ydl.prepare_filename(entry)
                    except Exception:
                        pass
                if self._last_filepath and Path(self._last_filepath).is_file():
                    name = Path(self._last_filepath).name
                    folder_label = "Música/Niki" if self.mode == "audio" else "Videos/Niki"
                    self.download_finished.emit(True, f"Descargado en {folder_label}: {name}", self._last_filepath)
                    return
                info = None
                self._last_filepath = ""
            except Exception:
                info = None
                self._last_filepath = ""

        try:
            info = extract_ytdlp_info_resilient(
                self.url,
                ydl_opts,
                download=True,
                is_cancelled_fn=self.isInterruptionRequested,
                progress_cb=self.progress_updated.emit,
                allow_auto_update=True,
            )
            if self.isInterruptionRequested():
                return
            if not self._last_filepath and isinstance(info, dict):
                entry = info["entries"][0] if (isinstance(info.get("entries"), list) and info["entries"]) else info
                try:
                    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                        self._last_filepath = ydl.prepare_filename(entry)
                except Exception:
                    pass
            name = Path(self._last_filepath).name if self._last_filepath else "archivo descargado"
            folder_label = "Música/Niki" if self.mode == "audio" else "Videos/Niki"
            self.download_finished.emit(True, f"Descargado en {folder_label}: {name}", self._last_filepath)
        except Exception as exc:
            err_txt = str(exc)
            if "drm" in err_txt.lower() or "spotify" in self.url.lower():
                msg = "Este contenido está protegido con DRM y no permite descarga directa."
            elif is_yt and (is_ytdlp_bot_error(exc) or "verificación anti-bot" in err_txt.lower()):
                msg = _build_bot_error_message()
                _set_cached_bot_error(self.url, msg)
            else:
                msg = f"No se pudo descargar: {err_txt[:220]}"
            self.download_finished.emit(False, msg, "")


# =============================================================================
#  WIDGETS MATERIAL DESIGN 3
# =============================================================================

class NavRailButton(QWidget):
    clicked = pyqtSignal()

    def __init__(self, label: str, icon_name: str, badge_color: str | None = None, parent=None):
        super().__init__(parent)
        self.label_text = label
        self.icon_name = icon_name
        self.badge_color = badge_color
        self._active = False
        self._palette = ACCENT_PRESETS["blue"]["dark"]
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedWidth(74)
        self.setToolTip(label)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 3, 6, 3)
        layout.setSpacing(3)
        layout.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.pill = QLabel()
        self.pill.setFixedSize(58, 32)
        self.pill.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self.pill, alignment=Qt.AlignmentFlag.AlignCenter)

        self.text_lbl = QLabel(label)
        self.text_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        font = QFont()
        font.setPointSize(8)
        self.text_lbl.setFont(font)
        layout.addWidget(self.text_lbl, alignment=Qt.AlignmentFlag.AlignCenter)
        self.update_style(self._palette)

    def set_compact(self, compact: bool, width: int = 74):
        w = max(48, int(width))
        self.setFixedWidth(w)
        pill_w = max(40, min(58, w - 12))
        self.pill.setFixedSize(pill_w, 32)
        self.text_lbl.setVisible(not compact)

    def set_active(self, active: bool):
        self._active = active
        self.update_style(self._palette)

    def update_style(self, palette: dict):
        self._palette = palette
        if self._active:
            bg = palette["primary_container"]
            icon_color = palette["on_primary_container"]
            text_color = palette["on_surface"]
            weight = "700"
        else:
            bg = "transparent"
            icon_color = self.badge_color if self.badge_color else palette["on_surface_variant"]
            text_color = palette["on_surface_variant"]
            weight = "500"
        self.pill.setStyleSheet(
            f"QLabel {{ background-color: {bg}; border-radius: 16px; }}"
            f"QLabel:hover {{ background-color: {bg if self._active else palette['surface_container_high']}; }}"
        )
        self.pill.setPixmap(render_svg_pixmap(self.icon_name, icon_color, 20))
        self.text_lbl.setStyleSheet(f"color: {text_color}; font-size: 10px; font-weight: {weight}; background: transparent;")

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
        super().mouseReleaseEvent(event)


class RoundedThumbWidget(QWidget):
    """Miniatura adaptativa de alta calidad con relación de aspecto real, sin recorte forzado y badge de duración."""
    clicked = pyqtSignal()

    def __init__(
        self,
        icon_name: str,
        duration_text: str,
        accent_color: str,
        palette: dict,
        radius: float = 16.0,
        platform_id: str = "",
        parent=None,
    ):
        super().__init__(parent)
        self._icon_name = icon_name
        self._duration_text = (duration_text or "").strip()
        self._accent_color = accent_color
        self._palette = palette
        self._radius = float(radius)
        self._platform_id = str(platform_id or "").strip().lower()
        self._pixmap: QPixmap | None = None
        self._cached_draw_pm: QPixmap | None = None
        self._cached_draw_key: tuple[int, int, int, int] = (0, 0, 0, 0)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setFixedHeight(152)

    @staticmethod
    def _strip_43_letterbox(pm: QPixmap) -> QPixmap:
        w = pm.width()
        h = pm.height()
        if w < 120 or h < 90:
            return pm
        aspect = w / float(h)
        if not (1.25 <= aspect <= 1.45):
            return pm
        img = pm.toImage()
        if img.isNull():
            return pm
        x_start = int(w * 0.1)
        x_end = int(w * 0.9)
        sample_xs = [x_start + int((x_end - x_start) * i / 9) for i in range(10)]
        max_bar = int(h * 0.20)
        top_b = 0
        while top_b < max_bar:
            if all(
                (c.red() <= 14 and c.green() <= 14 and c.blue() <= 14)
                for c in (img.pixelColor(x, top_b) for x in sample_xs)
            ):
                top_b += 2
            else:
                break
        bot_b = 0
        while bot_b < max_bar:
            if all(
                (c.red() <= 14 and c.green() <= 14 and c.blue() <= 14)
                for c in (img.pixelColor(x, h - 1 - bot_b) for x in sample_xs)
            ):
                bot_b += 2
            else:
                break
        sym = min(top_b, bot_b)
        if sym >= 12 and (h - sym * 2) > int(h * 0.55):
            return pm.copy(0, sym, w, h - sym * 2)
        return pm

    def set_pixmap(self, pm: QPixmap):
        if pm is None or pm.isNull():
            return
        self._pixmap = self._strip_43_letterbox(pm)
        self._cached_draw_pm = None
        self._cached_draw_key = (0, 0, 0, 0)
        self.update()

    def update_theme(self, palette: dict):
        self._palette = palette
        self._cached_draw_pm = None
        self._cached_draw_key = (0, 0, 0, 0)
        self.update()

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
        super().mouseReleaseEvent(event)

    def paintEvent(self, _event):
        iw, ih = self.width(), self.height()
        if iw <= 2 or ih <= 2:
            return
        bg_color = QColor(self._palette["surface_container_high"])
        pm_key = int(self._pixmap.cacheKey()) if (self._pixmap is not None and not self._pixmap.isNull()) else 0
        key = (iw, ih, pm_key, int(bg_color.rgba()))
        if self._cached_draw_pm is None or self._cached_draw_key != key:
            buf = QPixmap(iw, ih)
            buf.fill(Qt.GlobalColor.transparent)
            bp = QPainter(buf)
            bp.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            bp.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
            rect = QRectF(0.0, 0.0, float(iw), float(ih))
            rw, rh = float(iw), float(ih)
            clip_path = QPainterPath()
            clip_path.addRoundedRect(rect, self._radius, self._radius)
            bp.setClipPath(clip_path)
            bp.fillRect(rect, bg_color)

            pm = self._pixmap
            if pm is not None and not pm.isNull():
                pw = float(pm.width())
                ph = float(pm.height())
                src_ratio = pw / max(1.0, ph)
                dst_ratio = rw / max(1.0, rh)
                ratio_diff = abs(src_ratio - dst_ratio) / max(0.01, dst_ratio)
                if ratio_diff <= 0.18:
                    scale = max(rw / pw, rh / ph)
                    dw, dh = pw * scale, ph * scale
                    bp.drawPixmap(QRectF((rw - dw) * 0.5, (rh - dh) * 0.5, dw, dh), pm, QRectF(0.0, 0.0, pw, ph))
                else:
                    scale = min(rw / pw, rh / ph)
                    dw, dh = pw * scale, ph * scale
                    inner_rect = QRectF((rw - dw) * 0.5, (rh - dh) * 0.5, dw, dh)
                    inner_path = QPainterPath()
                    inner_path.addRoundedRect(inner_rect, 12.0, 12.0)
                    bp.save()
                    bp.setClipPath(inner_path)
                    bp.drawPixmap(inner_rect, pm, QRectF(0.0, 0.0, pw, ph))
                    bp.restore()
            else:
                badge_size = int(min(rw, rh, 82))
                badge = make_badge_pixmap(self._icon_name, self._palette["surface_container_high"], self._accent_color, badge_size, 18)
                bp.drawPixmap(int((rw - badge_size) * 0.5), int((rh - badge_size) * 0.5), badge)

            if self._platform_id:
                badge = get_cached_platform_badge(self._platform_id, height=20)
                if badge is not None and not badge.isNull():
                    bx, by = 8.0, 8.0
                    bp.setPen(Qt.PenStyle.NoPen)
                    bp.setBrush(QColor(0, 0, 0, 120))
                    bp.drawRoundedRect(
                        QRectF(bx - 2.0, by - 2.0, float(badge.width() + 4), float(badge.height() + 4)),
                        6.0,
                        6.0,
                    )
                    bp.drawPixmap(int(bx), int(by), badge)

            if self._duration_text:
                font = QFont(bp.font())
                font.setPointSize(8)
                font.setBold(True)
                bp.setFont(font)
                fm = QFontMetrics(font)
                tw = fm.horizontalAdvance(self._duration_text)
                th = fm.height()
                pill_w = tw + 14.0
                pill_h = th + 6.0
                pill_rect = QRectF(rw - pill_w - 8.0, rh - pill_h - 8.0, pill_w, pill_h)
                bp.setPen(Qt.PenStyle.NoPen)
                bp.setBrush(QColor(0, 0, 0, 195))
                bp.drawRoundedRect(pill_rect, 7.0, 7.0)
                bp.setPen(QColor("#FFFFFF"))
                bp.drawText(pill_rect, Qt.AlignmentFlag.AlignCenter, self._duration_text)

            bp.end()
            self._cached_draw_pm = buf
            self._cached_draw_key = key

        painter = QPainter(self)
        painter.drawPixmap(0, 0, self._cached_draw_pm)
        painter.end()


class MediaCard(QFrame):
    play_requested = pyqtSignal(dict)
    download_requested = pyqtSignal(dict)
    favorite_requested = pyqtSignal(dict)
    playlist_open_requested = pyqtSignal(dict)

    THUMB_W = 640
    THUMB_H = 360

    def __init__(self, item: dict, is_fav: bool, palette: dict, parent=None, thumb_height: int = 152):
        super().__init__(parent)
        self.item = item
        self.is_fav = is_fav
        self._palette = palette
        self._is_playlist = bool(item.get("is_playlist"))
        self._is_live = bool(item.get("is_live"))
        self.thumb_url = str(item.get("thumbnail") or "").strip()

        self.setObjectName("MediaCard")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setMinimumWidth(160)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(9)

        icon_name = "queue" if self._is_playlist else ("music_note" if item.get("kind") == "music" else "play_circle")
        pcolor = item.get("platform_color") or palette["primary"]
        self.thumb_lbl = RoundedThumbWidget(
            icon_name=icon_name,
            duration_text=str(item.get("duration_text") or ""),
            accent_color=pcolor,
            palette=palette,
            radius=16.0,
            platform_id=str(item.get("platform") or ""),
            parent=self,
        )
        self.thumb_lbl.setFixedHeight(max(96, int(thumb_height)))
        self.thumb_lbl.clicked.connect(lambda: self.play_requested.emit(self.item))
        layout.addWidget(self.thumb_lbl)

        meta_top = QHBoxLayout()
        meta_top.setSpacing(6)
        plat_pill = QLabel(item.get("platform_name") or item.get("platform") or "Red")
        plat_pill.setStyleSheet(
            f"background-color: {pcolor}; color: #FFFFFF; border-radius: 8px; "
            "padding: 2px 7px; font-size: 9px; font-weight: 700;"
        )
        meta_top.addWidget(plat_pill)
        if self._is_live:
            live_pill = QLabel("● EN VIVO")
            live_pill.setStyleSheet(
                "background-color: #D93025; color: #FFFFFF; border-radius: 8px; "
                "padding: 2px 7px; font-size: 9px; font-weight: 800;"
            )
            meta_top.addWidget(live_pill)
        elif self._is_playlist:
            pl_pill = QLabel("PLAYLIST")
            pl_pill.setObjectName("CategoryPill")
            meta_top.addWidget(pl_pill)
        elif item.get("kind") == "music":
            kind_pill = QLabel("Audio")
            kind_pill.setObjectName("CategoryPill")
            meta_top.addWidget(kind_pill)
        meta_top.addStretch()
        layout.addLayout(meta_top)

        title = str(item.get("title") or "Sin título")
        self.title_lbl = QLabel(title if len(title) <= 68 else title[:65] + "…")
        self.title_lbl.setObjectName("CardTitle")
        self.title_lbl.setWordWrap(True)
        self.title_lbl.setFixedHeight(36)
        self.title_lbl.setToolTip(title)
        layout.addWidget(self.title_lbl)

        sub_parts = [p for p in (item.get("artist"), item.get("views_text") or item.get("album")) if p]
        sub_text = " · ".join(sub_parts) or item.get("url", "")
        self.sub_lbl = QLabel(sub_text if len(sub_text) <= 50 else sub_text[:47] + "…")
        self.sub_lbl.setObjectName("CardDesc")
        self.sub_lbl.setToolTip(sub_text)
        layout.addWidget(self.sub_lbl)

        actions = QHBoxLayout()
        actions.setSpacing(6)
        self.play_btn = QPushButton("  Reproducir lista" if self._is_playlist else "  Reproducir")
        self.play_btn.setProperty("class", "TonalBtn")
        self.play_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.play_btn.clicked.connect(lambda: self.play_requested.emit(self.item))
        actions.addWidget(self.play_btn, 1)

        self.dl_btn = QToolButton()
        self.dl_btn.setProperty("class", "IconBtn")
        if self._is_playlist:
            self.dl_btn.setToolTip("Ver todos los videos de esta playlist")
            self.dl_btn.clicked.connect(lambda: self.playlist_open_requested.emit(self.item))
        else:
            self.dl_btn.setToolTip("Descargar (elegir calidad y resolución)")
            self.dl_btn.clicked.connect(lambda: self.download_requested.emit(self.item))
        self.dl_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        actions.addWidget(self.dl_btn)

        self.fav_btn = QToolButton()
        self.fav_btn.setProperty("class", "IconBtn")
        self.fav_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.fav_btn.clicked.connect(lambda: self.favorite_requested.emit(self.item))
        actions.addWidget(self.fav_btn)
        layout.addLayout(actions)

        self.update_theme(palette)

    def _sync_thumb_height(self):
        w = max(0, self.width() - 28)
        if w < 80:
            return
        target_h = max(112, min(260, int(round(w * 9.0 / 16.0))))
        if abs(self.thumb_lbl.height() - target_h) >= 8:
            self.thumb_lbl.setFixedHeight(target_h)
            self.updateGeometry()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._sync_thumb_height()

    def showEvent(self, event):
        super().showEvent(event)
        self._sync_thumb_height()

    def set_thumbnail_pixmap(self, pm: QPixmap):
        self.thumb_lbl.set_pixmap(pm)

    def set_favorite(self, is_fav: bool):
        self.is_fav = is_fav
        self._update_fav_icon()

    def _update_fav_icon(self):
        if self.is_fav:
            self.fav_btn.setIcon(make_icon("heart", "#E53935", 18))
            self.fav_btn.setToolTip("Quitar de Favoritos")
        else:
            self.fav_btn.setIcon(make_icon("heart_outline", self._palette["on_surface_variant"], 18))
            self.fav_btn.setToolTip("Guardar en Favoritos")

    def update_theme(self, palette: dict):
        self._palette = palette
        self.thumb_lbl.update_theme(palette)
        self.play_btn.setIcon(make_icon("play", palette["on_primary_container"], 16))
        self.dl_btn.setIcon(make_icon("queue" if self._is_playlist else "download", palette["on_surface_variant"], 18))
        self._update_fav_icon()


class QueueCard(QFrame):
    """Tarjeta compacta horizontal estilo 'A continuación' de YouTube / YT Music Android."""
    clicked = pyqtSignal(dict)

    THUMB_W = 104
    THUMB_H = 58
    CARD_H = 84

    def __init__(self, item: dict, active: bool, palette: dict, parent=None):
        super().__init__(parent)
        self.item = item
        self._palette = palette
        self.thumb_url = str(item.get("thumbnail") or "").strip()
        self.setObjectName("QueueCard")
        self.setProperty("active", "true" if active else "false")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setFixedHeight(self.CARD_H)

        lay = QHBoxLayout(self)
        lay.setContentsMargins(9, 8, 10, 8)
        lay.setSpacing(11)

        self.thumb_lbl = QLabel()
        self.thumb_lbl.setFixedSize(self.THUMB_W, self.THUMB_H)
        self.thumb_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        bg = palette["surface_container_high"]
        fg = item.get("platform_color") or palette["primary"]
        self.thumb_lbl.setStyleSheet(f"background-color: {bg}; border-radius: 12px;")
        self.thumb_lbl.setPixmap(make_badge_pixmap("music_note" if item.get("kind") == "music" else "play", bg, fg, 44, 12))
        lay.addWidget(self.thumb_lbl, 0, Qt.AlignmentFlag.AlignVCenter)

        col = QVBoxLayout()
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(2)
        title = str(item.get("title") or "Sin título")
        t_lbl = QLabel(title if len(title) <= 44 else title[:41] + "…")
        t_color = palette["on_primary_container"] if active else palette["on_surface"]
        t_lbl.setStyleSheet(f"font-size: 12px; font-weight: {'700' if active else '600'}; color: {t_color};")
        t_lbl.setWordWrap(True)
        t_lbl.setMaximumHeight(34)
        t_lbl.setToolTip(title)
        col.addWidget(t_lbl)

        meta = " · ".join(p for p in (item.get("artist") or item.get("platform_name"), item.get("duration_text")) if p)
        s_lbl = QLabel(meta if len(meta) <= 36 else meta[:33] + "…")
        s_color = palette["on_primary_container"] if active else palette["on_surface_variant"]
        s_lbl.setStyleSheet(f"font-size: 11px; color: {s_color};")
        col.addWidget(s_lbl)
        if active:
            now_lbl = QLabel("REPRODUCIENDO")
            now_lbl.setStyleSheet(
                f"font-size: 9px; font-weight: 800; color: {palette['primary']}; letter-spacing: 0.4px;"
            )
            col.addWidget(now_lbl)
        col.addStretch(1)
        lay.addLayout(col, 1)

    def set_thumbnail_pixmap(self, pm: QPixmap):
        if pm is None or pm.isNull():
            return
        self.thumb_lbl.setStyleSheet("background-color: transparent; border-radius: 12px;")
        ratio = pm.width() / float(max(1, pm.height()))
        plat_id = str(self.item.get("platform") or "")
        if 0.86 <= ratio <= 1.16:
            rendered = round_pixmap(pm, self.THUMB_H, self.THUMB_H, 12)
        else:
            rendered = round_pixmap(pm, self.THUMB_W, self.THUMB_H, 12)
        self.thumb_lbl.setPixmap(stamp_platform_badge(rendered, plat_id, badge_h=15, margin=5))

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit(self.item)
        super().mouseReleaseEvent(event)


class MacDownloadNotification(QWidget):
    """Notificación flotante externa (esquina inferior derecha del monitor) con el mismo estilo de FloatingDownloadCard."""
    closed = pyqtSignal(object)

    CARD_W = 400
    THUMB_SIZE = 56

    def __init__(
        self,
        ok: bool,
        title: str,
        subtitle: str,
        filepath: str,
        fallback_dir: Path,
        kind: str,
        thumb_pixmap: QPixmap | None,
        palette: dict,
        parent=None,
    ):
        super().__init__(
            parent,
            Qt.WindowType.Tool
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint,
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self._ok = bool(ok)
        self._filepath = filepath
        self._fallback_dir = fallback_dir
        self._kind = "music" if kind == "music" else "video"
        self._title_text = (title or "Archivo multimedia").strip()
        self._subtitle_text = (subtitle or "").strip()
        self._thumb_pixmap: QPixmap | None = thumb_pixmap
        self._palette = palette
        self._closing = False
        self._pos_anim: QPropertyAnimation | None = None

        avail_toast = _active_available_geometry(parent)
        eff_w = min(self.CARD_W + 12, max(260, avail_toast.width() - 24))
        self.setFixedWidth(eff_w)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(6, 6, 6, 6)

        self.card = QFrame()
        self.card.setObjectName("MacToastCard")
        self.card.setFrameShape(QFrame.Shape.NoFrame)
        self.card.setLineWidth(0)

        root = QHBoxLayout(self.card)
        root.setContentsMargins(14, 13, 14, 13)
        root.setSpacing(13)

        self.art_lbl = QLabel()
        self.art_lbl.setFixedSize(self.THUMB_SIZE, self.THUMB_SIZE)
        self.art_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        root.addWidget(self.art_lbl, alignment=Qt.AlignmentFlag.AlignTop)

        col = QVBoxLayout()
        col.setSpacing(5)

        head = QHBoxLayout()
        head.setSpacing(6)
        self.status_icon = QLabel()
        head.addWidget(self.status_icon)

        header_text = "NIKI · DESCARGA COMPLETADA" if self._ok else "NIKI · ERROR AL DESCARGAR"
        self.app_lbl = QLabel(header_text)
        head.addWidget(self.app_lbl, 1)

        self.close_btn = QToolButton()
        self.close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.close_btn.setFixedSize(22, 22)
        self.close_btn.clicked.connect(self.dismiss)
        head.addWidget(self.close_btn)
        col.addLayout(head)

        self.title_lbl = QLabel()
        self.title_lbl.setToolTip(self._title_text)
        col.addWidget(self.title_lbl)

        self.sub_lbl = QLabel(self._subtitle_text if len(self._subtitle_text) <= 72 else self._subtitle_text[:69] + "…")
        self.sub_lbl.setWordWrap(True)
        col.addWidget(self.sub_lbl)

        btns = QHBoxLayout()
        btns.setSpacing(8)
        btns.setContentsMargins(0, 4, 0, 0)
        btns.addStretch()

        self.folder_btn = QPushButton("  Abrir carpeta")
        self.folder_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.folder_btn.clicked.connect(self._on_open_folder)
        btns.addWidget(self.folder_btn)

        self.open_btn: QPushButton | None = None
        if self._ok and self._filepath:
            self.open_btn = QPushButton("  Abrir")
            self.open_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            self.open_btn.clicked.connect(self._on_open_file)
            btns.addWidget(self.open_btn)

        col.addLayout(btns)
        root.addLayout(col, 1)
        outer.addWidget(self.card)

        self.update_theme(palette)
        self.adjustSize()

        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self.dismiss)
        self._timer.start(8000 if self._ok else 10000)

    def _refresh_art(self):
        if self._thumb_pixmap is not None and not self._thumb_pixmap.isNull():
            self.art_lbl.setPixmap(round_pixmap(self._thumb_pixmap, self.THUMB_SIZE, self.THUMB_SIZE, 14))
        else:
            icon_name = "music_note" if self._kind == "music" else "movie"
            self.art_lbl.setPixmap(
                make_badge_pixmap(
                    icon_name,
                    self._palette["primary_container"],
                    self._palette["on_primary_container"],
                    self.THUMB_SIZE,
                    14,
                )
            )

    def update_theme(self, palette: dict):
        self._palette = palette
        accent = palette["primary"] if self._ok else palette["danger"]
        self.card.setStyleSheet(
            f"QFrame#MacToastCard {{"
            f"  background-color: {palette['card']};"
            f"  border: 1px solid {palette['outline_variant']};"
            f"  border-radius: 22px;"
            f"}}"
        )
        self.status_icon.setPixmap(render_svg_pixmap("check_circle" if self._ok else "error_outline", accent, 14))
        self.app_lbl.setStyleSheet(
            f"font-size: 9px; font-weight: 800; letter-spacing: 0.4px; color: {accent}; background: transparent;"
        )
        self.title_lbl.setStyleSheet(
            f"font-size: 13px; font-weight: 700; color: {palette['on_surface']}; background: transparent;"
        )
        t_font = QFont(self.title_lbl.font())
        t_font.setPointSize(10)
        t_font.setBold(True)
        self.title_lbl.setFont(t_font)
        elided = QFontMetrics(t_font).elidedText(self._title_text, Qt.TextElideMode.ElideRight, 294)
        self.title_lbl.setText(elided)

        self.sub_lbl.setStyleSheet(
            f"font-size: 11px; font-weight: 500; color: {palette['on_surface_variant']}; background: transparent;"
        )
        self.close_btn.setIcon(make_icon("close", palette["on_surface_variant"], 13))
        self.close_btn.setStyleSheet(
            f"QToolButton {{ background: transparent; border: 0px solid transparent; border-radius: 11px; }}"
            f"QToolButton:hover {{ background-color: {palette['surface_container_high']}; }}"
        )
        self.folder_btn.setIcon(make_icon("folder_open", palette["on_surface"], 14))
        self.folder_btn.setStyleSheet(
            f"QPushButton {{ background-color: {palette['surface_container_high']}; color: {palette['on_surface']};"
            f" border: 0px solid transparent; border-radius: 15px; min-height: 30px; padding: 0px 14px;"
            f" font-size: 11px; font-weight: 600; outline: 0; }}"
            f"QPushButton:hover {{ background-color: {palette['primary_container']}; color: {palette['on_primary_container']}; }}"
        )
        if self.open_btn is not None:
            self.open_btn.setIcon(make_icon("open_external", palette["on_primary"], 14))
            self.open_btn.setStyleSheet(
                f"QPushButton {{ background-color: {palette['primary']}; color: {palette['on_primary']};"
                f" border: 0px solid transparent; border-radius: 15px; min-height: 30px; padding: 0px 16px;"
                f" font-size: 11px; font-weight: 700; outline: 0; }}"
                f"QPushButton:hover {{ background-color: {palette['primary_hover']}; }}"
            )
        self._refresh_art()

    def move_smooth(self, target_pos: QPoint, animate: bool = True):
        if self._closing:
            return
        if self._pos_anim is not None:
            self._pos_anim.stop()
            self._pos_anim = None
        if not animate or self.pos() == target_pos:
            self.move(target_pos)
            return
        anim = QPropertyAnimation(self, b"pos", self)
        anim.setDuration(240)
        anim.setStartValue(self.pos())
        anim.setEndValue(target_pos)
        anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._pos_anim = anim
        anim.start()

    def animate_in(self, target_pos: QPoint):
        screen = self.screen() or QApplication.primaryScreen()
        avail = screen.availableGeometry() if screen else self.geometry()
        self.move(QPoint(avail.right() + 24, target_pos.y()))
        self.show()
        self.raise_()
        self.move_smooth(target_pos, animate=True)

    def _on_open_file(self):
        open_file_in_os(self._filepath)
        self.dismiss()

    def _on_open_folder(self):
        open_folder_select_file(self._filepath, fallback_dir=self._fallback_dir)
        self.dismiss()

    def enterEvent(self, event):
        self._timer.stop()
        super().enterEvent(event)

    def leaveEvent(self, event):
        if not self._closing:
            self._timer.start(3500)
        super().leaveEvent(event)

    def dismiss(self):
        if self._closing:
            return
        self._closing = True
        self._timer.stop()
        if self._pos_anim is not None:
            self._pos_anim.stop()
        screen = self.screen() or QApplication.primaryScreen()
        avail = screen.availableGeometry() if screen else self.geometry()
        end_pos = QPoint(avail.right() + 30, self.y())
        anim = QPropertyAnimation(self, b"pos", self)
        anim.setDuration(190)
        anim.setStartValue(self.pos())
        anim.setEndValue(end_pos)
        anim.setEasingCurve(QEasingCurve.Type.InCubic)
        anim.finished.connect(self._finalize_close)
        self._pos_anim = anim
        anim.start()

    def _finalize_close(self):
        self.hide()
        self.closed.emit(self)
        self.deleteLater()


class FloatingDownloadCard(QWidget):
    """Notificación flotante externa de progreso (esquina inferior derecha del monitor)."""
    dismissed = pyqtSignal(object)

    CARD_W = 400
    THUMB_SIZE = 56

    def __init__(
        self,
        title: str,
        kind: str,
        thumb_url: str,
        thumb_pixmap: QPixmap | None,
        palette: dict,
        parent=None,
    ):
        super().__init__(
            parent,
            Qt.WindowType.Tool
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint,
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)

        self.title_text = (title or "Descargando contenido").strip()
        self.kind = "music" if kind == "music" else "video"
        self.thumb_url = (thumb_url or "").strip()
        self._palette = palette
        self._thumb_pixmap: QPixmap | None = thumb_pixmap
        self._closing = False
        self._hidden_by_user = False
        self._is_indeterminate = True
        self._pos_anim: QPropertyAnimation | None = None
        self._prog_anim: QPropertyAnimation | None = None

        avail_dl = _active_available_geometry(parent)
        eff_w = min(self.CARD_W + 12, max(260, avail_dl.width() - 24))
        self.setFixedWidth(eff_w)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(6, 6, 6, 6)

        self.card = QFrame()
        self.card.setObjectName("FloatingDownloadCard")
        self.card.setFrameShape(QFrame.Shape.NoFrame)
        self.card.setLineWidth(0)

        root = QHBoxLayout(self.card)
        root.setContentsMargins(14, 13, 14, 13)
        root.setSpacing(13)

        self.art_lbl = QLabel()
        self.art_lbl.setFixedSize(self.THUMB_SIZE, self.THUMB_SIZE)
        self.art_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        root.addWidget(self.art_lbl, alignment=Qt.AlignmentFlag.AlignVCenter)

        col = QVBoxLayout()
        col.setSpacing(5)

        top_row = QHBoxLayout()
        top_row.setSpacing(6)
        self.type_icon = QLabel()
        top_row.addWidget(self.type_icon)

        folder_lbl = "NIKI · MÚSICA" if self.kind == "music" else "NIKI · VIDEO"
        self.badge_lbl = QLabel(folder_lbl)
        top_row.addWidget(self.badge_lbl)
        top_row.addStretch()

        self.pct_lbl = QLabel("0%")
        self.pct_lbl.setMinimumWidth(38)
        self.pct_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        top_row.addWidget(self.pct_lbl)

        self.close_btn = QToolButton()
        self.close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.close_btn.setToolTip("Ocultar tarjeta (la descarga continúa)")
        self.close_btn.setFixedSize(22, 22)
        self.close_btn.clicked.connect(self.hide_by_user)
        top_row.addWidget(self.close_btn)
        col.addLayout(top_row)

        self.title_lbl = QLabel()
        self.title_lbl.setToolTip(self.title_text)
        col.addWidget(self.title_lbl)

        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 0)
        self.progress_bar.setTextVisible(False)
        self.progress_bar.setFixedHeight(6)
        col.addWidget(self.progress_bar)

        self.status_lbl = QLabel("Preparando descarga...")
        col.addWidget(self.status_lbl)

        root.addLayout(col, 1)
        outer.addWidget(self.card)
        self.update_theme(palette)
        self.adjustSize()

    def _refresh_art(self):
        if self._thumb_pixmap is not None and not self._thumb_pixmap.isNull():
            self.art_lbl.setPixmap(round_pixmap(self._thumb_pixmap, self.THUMB_SIZE, self.THUMB_SIZE, 14))
        else:
            icon_name = "music_note" if self.kind == "music" else "movie"
            self.art_lbl.setPixmap(
                make_badge_pixmap(
                    icon_name,
                    self._palette["primary_container"],
                    self._palette["on_primary_container"],
                    self.THUMB_SIZE,
                    14,
                )
            )

    def set_thumbnail_pixmap(self, pm: QPixmap):
        self._thumb_pixmap = pm
        self._refresh_art()

    def update_theme(self, palette: dict):
        self._palette = palette
        self.card.setStyleSheet(
            f"QFrame#FloatingDownloadCard {{"
            f"  background-color: {palette['card']};"
            f"  border: 1px solid {palette['outline_variant']};"
            f"  border-radius: 22px;"
            f"}}"
        )
        self.type_icon.setPixmap(render_svg_pixmap("download", palette["primary"], 13))
        self.badge_lbl.setStyleSheet(
            f"font-size: 9px; font-weight: 800; letter-spacing: 0.4px;"
            f" color: {palette['primary']}; background: transparent;"
        )
        self.pct_lbl.setStyleSheet(
            f"font-size: 13px; font-weight: 800; color: {palette['primary']}; background: transparent;"
        )
        self.title_lbl.setStyleSheet(
            f"font-size: 13px; font-weight: 700; color: {palette['on_surface']}; background: transparent;"
        )
        t_font = QFont(self.title_lbl.font())
        t_font.setPointSize(10)
        t_font.setBold(True)
        self.title_lbl.setFont(t_font)
        elided = QFontMetrics(t_font).elidedText(self.title_text, Qt.TextElideMode.ElideRight, 294)
        self.title_lbl.setText(elided)

        self.status_lbl.setStyleSheet(
            f"font-size: 11px; font-weight: 500; color: {palette['on_surface_variant']}; background: transparent;"
        )
        self.progress_bar.setStyleSheet(
            f"QProgressBar {{"
            f"  background-color: {palette['surface_container_high']};"
            f"  border: 0px solid transparent;"
            f"  border-radius: 3px;"
            f"}}"
            f"QProgressBar::chunk {{"
            f"  background-color: {palette['primary']};"
            f"  border-radius: 3px;"
            f"}}"
        )
        self.close_btn.setIcon(make_icon("close", palette["on_surface_variant"], 13))
        self.close_btn.setStyleSheet(
            f"QToolButton {{ background: transparent; border: 0px solid transparent; border-radius: 11px; }}"
            f"QToolButton:hover {{ background-color: {palette['surface_container_high']}; }}"
        )
        self._refresh_art()

    def update_progress(self, pct: int, text: str):
        if self._closing:
            return
        safe_pct = max(0, min(100, int(pct)))
        clean_text = (text or "").strip()
        is_processing = (
            "procesando" in clean_text.lower()
            or "preparando" in clean_text.lower()
            or "iniciando" in clean_text.lower()
            or "instalando" in clean_text.lower()
            or "conectando" in clean_text.lower()
            or "extrayendo" in clean_text.lower()
        )
        self.pct_lbl.setText(f"{safe_pct}%")
        if clean_text:
            shown = clean_text if len(clean_text) <= 46 else clean_text[:43] + "…"
            self.status_lbl.setText(shown)

        if is_processing and safe_pct in (0, 99):
            if not self._is_indeterminate:
                if self._prog_anim is not None:
                    self._prog_anim.stop()
                self.progress_bar.setRange(0, 0)
                self._is_indeterminate = True
            return

        if self._is_indeterminate:
            self.progress_bar.setRange(0, 100)
            self.progress_bar.setValue(safe_pct)
            self._is_indeterminate = False
            return

        cur = self.progress_bar.value()
        if safe_pct == cur:
            return
        if self._prog_anim is not None:
            self._prog_anim.stop()
        anim = QPropertyAnimation(self.progress_bar, b"value", self)
        anim.setDuration(180)
        anim.setStartValue(cur)
        anim.setEndValue(safe_pct)
        anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._prog_anim = anim
        anim.start()

    def move_smooth(self, target_pos: QPoint, animate: bool = True):
        if self._closing or self._hidden_by_user:
            return
        if self._pos_anim is not None:
            self._pos_anim.stop()
            self._pos_anim = None
        if not animate or self.pos() == target_pos:
            self.move(target_pos)
            return
        anim = QPropertyAnimation(self, b"pos", self)
        anim.setDuration(240)
        anim.setStartValue(self.pos())
        anim.setEndValue(target_pos)
        anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._pos_anim = anim
        anim.start()

    def animate_in(self, target_pos: QPoint):
        screen = self.screen() or QApplication.primaryScreen()
        avail = screen.availableGeometry() if screen else self.geometry()
        self.move(QPoint(avail.right() + 24, target_pos.y()))
        self.show()
        self.raise_()
        self.move_smooth(target_pos, animate=True)

    def hide_by_user(self):
        self._hidden_by_user = True
        self.hide()

    def dismiss(self):
        if self._closing:
            return
        self._closing = True
        if self._prog_anim is not None:
            self._prog_anim.stop()
        if self._pos_anim is not None:
            self._pos_anim.stop()
        if not self.isVisible():
            self.dismissed.emit(self)
            self.deleteLater()
            return
        screen = self.screen() or QApplication.primaryScreen()
        avail = screen.availableGeometry() if screen else self.geometry()
        anim = QPropertyAnimation(self, b"pos", self)
        anim.setDuration(200)
        anim.setStartValue(self.pos())
        anim.setEndValue(QPoint(avail.right() + 30, self.y()))
        anim.setEasingCurve(QEasingCurve.Type.InCubic)
        anim.finished.connect(self._finalize_dismiss)
        self._pos_anim = anim
        anim.start()

    def _finalize_dismiss(self):
        self.hide()
        self.dismissed.emit(self)
        self.deleteLater()


class DownloadCard(QFrame):
    """Tarjeta horizontal para el apartado Descargas de Niki."""
    play_requested = pyqtSignal(dict)
    open_requested = pyqtSignal(str)
    folder_requested = pyqtSignal(str)
    delete_requested = pyqtSignal(dict)

    THUMB_W = 128
    THUMB_H = 72

    def __init__(self, item: dict, palette: dict, parent=None):
        super().__init__(parent)
        self.item = item
        self._palette = palette
        self.thumb_url = str(item.get("thumbnail") or "").strip()
        self.setObjectName("DownloadCard")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

        lay = QHBoxLayout(self)
        lay.setContentsMargins(12, 10, 14, 10)
        lay.setSpacing(14)

        self.thumb_lbl = QLabel()
        self.thumb_lbl.setFixedSize(self.THUMB_W, self.THUMB_H)
        self.thumb_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.thumb_lbl.setCursor(Qt.CursorShape.PointingHandCursor)
        self.thumb_lbl.mouseReleaseEvent = lambda e: self.play_requested.emit(self.item) if e.button() == Qt.MouseButton.LeftButton else None
        bg = palette["surface_container_high"]
        fg = item.get("platform_color") or palette["primary"]
        self.thumb_lbl.setStyleSheet(f"background-color: {bg}; border-radius: 12px;")
        self.thumb_lbl.setPixmap(make_badge_pixmap("music_note" if item.get("kind") == "music" else "movie", bg, fg, 54, 12))
        lay.addWidget(self.thumb_lbl)

        info = QVBoxLayout()
        info.setSpacing(4)

        badges = QHBoxLayout()
        badges.setSpacing(6)
        folder_lbl = "Música/Niki" if item.get("kind") == "music" else "Videos/Niki"
        folder_pill = QLabel(folder_lbl)
        pcolor = "#0B7A4B" if item.get("kind") == "music" else palette["primary"]
        folder_pill.setStyleSheet(
            f"background-color: {pcolor}; color: #FFFFFF; border-radius: 8px; padding: 2px 8px; font-size: 9px; font-weight: 700;"
        )
        badges.addWidget(folder_pill)

        ext_txt = str(item.get("file_ext") or "").upper().lstrip(".")
        if ext_txt:
            ep = QLabel(ext_txt)
            ep.setObjectName("CategoryPill")
            badges.addWidget(ep)

        size_txt = str(item.get("size_text") or "")
        if size_txt:
            sp = QLabel(size_txt)
            sp.setObjectName("CategoryPill")
            badges.addWidget(sp)

        date_txt = str(item.get("date_text") or "")
        if date_txt:
            dp = QLabel(date_txt)
            dp.setObjectName("StatusText")
            badges.addWidget(dp)
        badges.addStretch()
        info.addLayout(badges)

        title = str(item.get("title") or "Archivo descargado")
        t_lbl = QLabel(title if len(title) <= 84 else title[:81] + "…")
        t_lbl.setObjectName("CardTitle")
        t_lbl.setToolTip(title)
        info.addWidget(t_lbl)

        sub_parts = [p for p in (item.get("artist"), item.get("filename")) if p]
        s_lbl = QLabel(" · ".join(sub_parts))
        s_lbl.setObjectName("CardDesc")
        s_lbl.setToolTip(str(item.get("local_path") or ""))
        info.addWidget(s_lbl)
        lay.addLayout(info, 1)

        actions = QHBoxLayout()
        actions.setSpacing(6)

        self.play_btn = QPushButton("  Reproducir")
        self.play_btn.setProperty("class", "TonalBtn")
        self.play_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.play_btn.clicked.connect(lambda: self.play_requested.emit(self.item))
        actions.addWidget(self.play_btn)

        self.open_btn = QPushButton("  Abrir")
        self.open_btn.setProperty("class", "OutlineBtn")
        self.open_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.open_btn.clicked.connect(lambda: self.open_requested.emit(str(self.item.get("local_path") or "")))
        actions.addWidget(self.open_btn)

        self.folder_btn = QToolButton()
        self.folder_btn.setProperty("class", "IconBtn")
        self.folder_btn.setToolTip("Abrir carpeta")
        self.folder_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.folder_btn.clicked.connect(lambda: self.folder_requested.emit(str(self.item.get("local_path") or "")))
        actions.addWidget(self.folder_btn)

        self.del_btn = QToolButton()
        self.del_btn.setProperty("class", "IconBtn")
        self.del_btn.setToolTip("Eliminar archivo")
        self.del_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.del_btn.clicked.connect(lambda: self.delete_requested.emit(self.item))
        actions.addWidget(self.del_btn)
        lay.addLayout(actions)

        self.update_theme(palette)

    def set_thumbnail_pixmap(self, pm: QPixmap):
        self.thumb_lbl.setStyleSheet("background-color: transparent; border-radius: 12px;")
        self.thumb_lbl.setPixmap(round_pixmap(pm, self.THUMB_W, self.THUMB_H, 12))

    def update_theme(self, palette: dict):
        self._palette = palette
        self.play_btn.setIcon(make_icon("play", palette["on_primary_container"], 16))
        self.open_btn.setIcon(make_icon("open_external", palette["on_surface"], 15))
        self.folder_btn.setIcon(make_icon("folder_open", palette["on_surface_variant"], 18))
        self.del_btn.setIcon(make_icon("trash", palette["danger"], 18))


class RoundedVideoView(QWidget):
    """Lienzo de video nativo basado en QImage/QVideoSink: 0 bordes negros, esquinas redondeadas reales y recorte seguro de letterbox quemado."""

    def __init__(self, parent=None, corner_radius: float = 22.0, attach_video_sink: bool = True):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, False)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.video_sink = QVideoSink(self) if (attach_video_sink and VIDEO_SINK_AVAILABLE) else None
        if self.video_sink is not None:
            self.video_sink.videoFrameChanged.connect(self._on_video_frame)
        self._image: QImage | None = None
        self._default_radius = float(corner_radius)
        self._corner_radius = float(corner_radius)
        self._fullscreen = False
        self._frame_count = 0
        self._crop_tb = 0
        self._crop_lr = 0
        self._last_img_size = (0, 0)
        self._pending_tb: int | None = None
        self._pending_tb_hits = 0
        self._pending_lr: int | None = None
        self._pending_lr_hits = 0

    def reset_crop(self):
        self._image = None
        self._frame_count = 0
        self._crop_tb = 0
        self._crop_lr = 0
        self._last_img_size = (0, 0)
        self._pending_tb = None
        self._pending_tb_hits = 0
        self._pending_lr = None
        self._pending_lr_hits = 0
        self.update()

    def set_corner_radius(self, radius: float):
        r = max(0.0, float(radius))
        if abs(self._corner_radius - r) > 0.25:
            self._corner_radius = r
            self.update()

    def set_fullscreen_mode(self, enabled: bool):
        self._fullscreen = bool(enabled)
        self._corner_radius = 0.0 if self._fullscreen else self._default_radius
        self.update()

    @staticmethod
    def _is_black_row(img: QImage, y: int, sample_xs: list[int]) -> bool:
        for x in sample_xs:
            c = img.pixelColor(x, y)
            if c.red() > 14 or c.green() > 14 or c.blue() > 14:
                return False
        return True

    @staticmethod
    def _is_black_col(img: QImage, x: int, sample_ys: list[int]) -> bool:
        for y in sample_ys:
            c = img.pixelColor(x, y)
            if c.red() > 14 or c.green() > 14 or c.blue() > 14:
                return False
        return True

    def _detect_burned_bars(self, img: QImage):
        w = img.width()
        h = img.height()
        if w < 120 or h < 120:
            return

        x_start = int(w * 0.08)
        x_end = int(w * 0.92)
        sample_xs = [x_start + int((x_end - x_start) * i / 13) for i in range(14)]
        y_start = int(h * 0.08)
        y_end = int(h * 0.92)
        sample_ys = [y_start + int((y_end - y_start) * i / 13) for i in range(14)]

        max_tb = int(h * 0.24)
        top_b = 0
        while top_b < max_tb and self._is_black_row(img, top_b, sample_xs):
            top_b += 2
        bot_b = 0
        while bot_b < max_tb and self._is_black_row(img, h - 1 - bot_b, sample_xs):
            bot_b += 2

        if top_b >= max_tb and bot_b >= max_tb:
            return

        sym_tb = min(top_b, bot_b)
        if sym_tb < 6:
            sym_tb = 0
        if sym_tb < self._crop_tb:
            self._crop_tb = sym_tb
            self._pending_tb = None
            self._pending_tb_hits = 0
        elif sym_tb > self._crop_tb:
            if self._pending_tb is not None and abs(sym_tb - self._pending_tb) <= 6:
                self._pending_tb_hits += 1
                if self._pending_tb_hits >= 2:
                    self._crop_tb = sym_tb
                    self._pending_tb = None
                    self._pending_tb_hits = 0
            else:
                self._pending_tb = sym_tb
                self._pending_tb_hits = 1

        max_lr = int(w * 0.24)
        left_b = 0
        while left_b < max_lr and self._is_black_col(img, left_b, sample_ys):
            left_b += 2
        right_b = 0
        while right_b < max_lr and self._is_black_col(img, w - 1 - right_b, sample_ys):
            right_b += 2

        if left_b >= max_lr and right_b >= max_lr:
            return

        sym_lr = min(left_b, right_b)
        if sym_lr < 6:
            sym_lr = 0
        if sym_lr < self._crop_lr:
            self._crop_lr = sym_lr
            self._pending_lr = None
            self._pending_lr_hits = 0
        elif sym_lr > self._crop_lr:
            if self._pending_lr is not None and abs(sym_lr - self._pending_lr) <= 6:
                self._pending_lr_hits += 1
                if self._pending_lr_hits >= 2:
                    self._crop_lr = sym_lr
                    self._pending_lr = None
                    self._pending_lr_hits = 0
            else:
                self._pending_lr = sym_lr
                self._pending_lr_hits = 1

    def set_image(self, img: QImage):
        if img is None or img.isNull():
            return
        size_key = (img.width(), img.height())
        if size_key != self._last_img_size:
            self._last_img_size = size_key
            self._crop_tb = 0
            self._crop_lr = 0
            self._pending_tb = None
            self._pending_tb_hits = 0
            self._pending_lr = None
            self._pending_lr_hits = 0
            self._frame_count = 0

        self._image = img
        if self._frame_count <= 24 or (self._frame_count % 12 == 0):
            self._detect_burned_bars(img)
        self._frame_count += 1
        if self.isVisible():
            self.update()

    def _on_video_frame(self, frame):
        if not self.isVisible():
            return
        if frame is None or not frame.isValid():
            return
        img = frame.toImage()
        self.set_image(img)

    def paintEvent(self, _event):
        painter = QPainter(self)
        if not self._fullscreen:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

        widget_rect = QRectF(self.rect())
        if self._fullscreen:
            painter.fillRect(widget_rect, QColor("#000000"))

        img = self._image
        if img is None or img.isNull():
            painter.end()
            return

        iw = img.width()
        ih = img.height()
        cx = max(0, min(self._crop_lr, iw // 4))
        cy = max(0, min(self._crop_tb, ih // 4))
        cw = max(1, iw - cx * 2)
        ch = max(1, ih - cy * 2)
        src_rect = QRectF(cx, cy, cw, ch)

        scale = min(widget_rect.width() / cw, widget_rect.height() / ch)
        dw = cw * scale
        dh = ch * scale
        dx = (widget_rect.width() - dw) * 0.5
        dy = (widget_rect.height() - dh) * 0.5
        dst_rect = QRectF(dx, dy, dw, dh)

        if self._corner_radius > 0.0:
            path = QPainterPath()
            path.addRoundedRect(dst_rect, self._corner_radius, self._corner_radius)
            painter.setClipPath(path)

        painter.drawImage(dst_rect, img, src_rect)
        painter.end()


_PYAV_INSTALL_LOCK = threading.Lock()
_PYAV_READY = False


def ensure_pyav_installed() -> bool:
    global _PYAV_READY
    if _PYAV_READY:
        return True
    with _PYAV_INSTALL_LOCK:
        if _PYAV_READY:
            return True
        try:
            import av  # noqa: F401
            _PYAV_READY = True
            return True
        except ImportError:
            if is_frozen():
                return False
            print("[Niki] Instalando motor multimedia seguro (PyAV)...")
            cmd = [sys.executable, "-m", "pip", "install", "--upgrade", "--progress-bar", "off", "av"]
            kwargs = {"capture_output": True, "text": True}
            kwargs.update(win_silent_subprocess_kwargs())
            proc = subprocess.run(cmd, **kwargs)
            if proc.returncode != 0:
                in_venv = sys.prefix != getattr(sys, "base_prefix", sys.prefix)
                if not in_venv:
                    proc = subprocess.run(
                        [sys.executable, "-m", "pip", "install", "--upgrade", "--user", "--progress-bar", "off", "av"],
                        **kwargs,
                    )
            if proc.returncode == 0:
                importlib.invalidate_caches()
                try:
                    import av  # noqa: F401
                    _PYAV_READY = True
                    return True
                except ImportError:
                    return False
            return False


class AvAudioOutput:
    def __init__(self, player: "AvMediaPlayer"):
        self._player = player
        self._volume = 0.85
        self._muted = False

    def setVolume(self, vol: float):
        self._volume = max(0.0, min(1.0, float(vol)))
        self._player._apply_audio_volume()

    def setMuted(self, muted: bool):
        self._muted = bool(muted)
        self._player._apply_audio_volume()

    def isMuted(self) -> bool:
        return self._muted


class _AvSession:
    def __init__(self, gen_id: int, url: str):
        self.gen_id = gen_id
        self.url = url
        self.stop_event = threading.Event()
        self.pause_event = threading.Event()
        self.pause_event.set()
        self.seek_lock = threading.Lock()
        self.seek_target_ms: int | None = None
        self.pcm_lock = threading.Lock()
        self.pcm_queue: deque[bytes] = deque()
        self.pcm_queued_bytes = 0


class AvMediaPlayer(QObject):
    """Reproductor nativo directo sobre PyAV + QAudioSink (inmune a HEVCVideoExtensionEncoder / 0xC0000409)."""

    positionChanged = pyqtSignal(int)
    durationChanged = pyqtSignal(int)
    playbackStateChanged = pyqtSignal(object)
    mediaStatusChanged = pyqtSignal(object)
    errorOccurred = pyqtSignal(object, str)
    frameReady = pyqtSignal(QImage)

    _internal_audio_ready = pyqtSignal(int, int)
    _internal_audio_reset = pyqtSignal(int, int)
    _internal_duration = pyqtSignal(int, int)
    _internal_eof = pyqtSignal(int)
    _internal_error = pyqtSignal(int, str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._source_url = QUrl()
        self._state = QMediaPlayer.PlaybackState.StoppedState
        self._audio_out: AvAudioOutput | None = None
        self._gen_id = 0
        self._session: _AvSession | None = None
        self._worker: threading.Thread | None = None

        self._audio_sink = None
        self._audio_io = None
        self._sample_rate = 48000
        self._audio_clock_base_ms = 0
        self._has_audio = False
        self._video_clock_base_ms = 0
        self._wall_start = 0.0
        self._last_pos_ms = 0
        self._duration_ms = 0
        self._eof_reached = False

        self._feed_timer = QTimer(self)
        self._feed_timer.setInterval(12)
        self._feed_timer.timeout.connect(self._on_tick)

        self._internal_audio_ready.connect(self._setup_audio_sink, Qt.ConnectionType.QueuedConnection)
        self._internal_audio_reset.connect(self._reset_audio_sink, Qt.ConnectionType.QueuedConnection)
        self._internal_duration.connect(self._on_session_duration, Qt.ConnectionType.QueuedConnection)
        self._internal_eof.connect(self._on_session_eof, Qt.ConnectionType.QueuedConnection)
        self._internal_error.connect(self._on_session_error, Qt.ConnectionType.QueuedConnection)

    def setAudioOutput(self, out: AvAudioOutput | None):
        self._audio_out = out
        self._apply_audio_volume()

    def setVideoOutput(self, _out):
        pass

    def videoOutput(self):
        return None

    def setVideoSink(self, _sink):
        pass

    def videoSink(self):
        return None

    def source(self) -> QUrl:
        return self._source_url

    def playbackState(self):
        return self._state

    def _set_state(self, new_state):
        if self._state != new_state:
            self._state = new_state
            self.playbackStateChanged.emit(new_state)

    def _apply_audio_volume(self):
        if self._audio_sink is None or self._audio_out is None:
            return
        vol = 0.0 if self._audio_out.isMuted() else self._audio_out._volume
        self._audio_sink.setVolume(vol)

    def _pick_audio_rate(self) -> int:
        if not AUDIO_SINK_AVAILABLE:
            return 48000
        try:
            dev = QMediaDevices.defaultAudioOutput()
            for rate in (48000, 44100):
                fmt = QAudioFormat()
                fmt.setSampleRate(rate)
                fmt.setChannelCount(2)
                fmt.setSampleFormat(QAudioFormat.SampleFormat.Int16)
                if dev.isFormatSupported(fmt):
                    return rate
            pref = dev.preferredFormat()
            if pref.sampleRate() > 0:
                return pref.sampleRate()
        except Exception:
            pass
        return 48000

    def _teardown_audio_sink(self):
        if self._audio_sink is not None:
            try:
                self._audio_sink.stop()
            except Exception:
                pass
            self._audio_sink.deleteLater()
            self._audio_sink = None
        self._audio_io = None

    def _setup_audio_sink(self, gen_id: int, sample_rate: int):
        if gen_id != self._gen_id or not AUDIO_SINK_AVAILABLE:
            return
        self._teardown_audio_sink()
        self._sample_rate = max(8000, int(sample_rate))
        fmt = QAudioFormat()
        fmt.setSampleRate(self._sample_rate)
        fmt.setChannelCount(2)
        fmt.setSampleFormat(QAudioFormat.SampleFormat.Int16)
        dev = QMediaDevices.defaultAudioOutput()
        self._audio_sink = QAudioSink(dev, fmt, self)
        self._audio_sink.setBufferSize(self._sample_rate * 4 // 3)
        self._apply_audio_volume()
        self._audio_io = self._audio_sink.start()
        if self._state == QMediaPlayer.PlaybackState.PausedState:
            self._audio_sink.suspend()

    def _reset_audio_sink(self, gen_id: int, base_ms: int):
        if gen_id != self._gen_id:
            return
        self._audio_clock_base_ms = max(0, int(base_ms))
        self._video_clock_base_ms = self._audio_clock_base_ms
        self._wall_start = time.monotonic()
        self._last_pos_ms = self._audio_clock_base_ms
        if self._audio_sink is not None:
            try:
                self._audio_sink.reset()
                self._audio_io = self._audio_sink.start()
                if self._state == QMediaPlayer.PlaybackState.PausedState:
                    self._audio_sink.suspend()
            except Exception:
                self._setup_audio_sink(gen_id, self._sample_rate)

    def _on_session_duration(self, gen_id: int, dur_ms: int):
        if gen_id != self._gen_id:
            return
        self._duration_ms = max(0, int(dur_ms))
        self.durationChanged.emit(self._duration_ms)

    def _on_session_eof(self, gen_id: int):
        if gen_id != self._gen_id:
            return
        self._eof_reached = True

    def _on_session_error(self, gen_id: int, msg: str):
        if gen_id != self._gen_id:
            return
        self.stop()
        self.errorOccurred.emit(QMediaPlayer.Error.ResourceError, msg)

    def _current_clock_ms(self) -> int:
        if self._has_audio and self._audio_sink is not None:
            return self._audio_clock_base_ms + int(self._audio_sink.processedUSecs() // 1000)
        if self._state == QMediaPlayer.PlaybackState.PlayingState and self._wall_start > 0.0:
            return self._video_clock_base_ms + int((time.monotonic() - self._wall_start) * 1000)
        return self._last_pos_ms

    def _on_tick(self):
        sess = self._session
        if sess is None or sess.gen_id != self._gen_id:
            return

        if self._audio_sink is not None and self._audio_io is not None and self._state == QMediaPlayer.PlaybackState.PlayingState:
            bytes_free = self._audio_sink.bytesFree()
            if bytes_free > 0:
                chunks: list[bytes] = []
                taken = 0
                with sess.pcm_lock:
                    while sess.pcm_queue and taken < bytes_free:
                        head = sess.pcm_queue[0]
                        need = bytes_free - taken
                        if len(head) <= need:
                            sess.pcm_queue.popleft()
                            sess.pcm_queued_bytes -= len(head)
                            chunks.append(head)
                            taken += len(head)
                        else:
                            chunks.append(head[:need])
                            sess.pcm_queue[0] = head[need:]
                            sess.pcm_queued_bytes -= need
                            taken += need
                if chunks:
                    self._audio_io.write(b"".join(chunks))

        if self._state == QMediaPlayer.PlaybackState.PlayingState:
            cur = self._current_clock_ms()
            if self._duration_ms > 0:
                cur = min(cur, self._duration_ms)
            self._last_pos_ms = cur
            self.positionChanged.emit(cur)

        if self._eof_reached:
            with sess.pcm_lock:
                empty = not sess.pcm_queue
            if empty:
                self._eof_reached = False
                self._feed_timer.stop()
                self._teardown_audio_sink()
                self._set_state(QMediaPlayer.PlaybackState.StoppedState)
                self.mediaStatusChanged.emit(QMediaPlayer.MediaStatus.EndOfMedia)

    def setSource(self, url: QUrl):
        self.stop()
        self._source_url = QUrl(url) if url is not None else QUrl()

    def play(self):
        if self._state == QMediaPlayer.PlaybackState.PausedState and self._session is not None:
            self._wall_start = time.monotonic()
            self._session.pause_event.set()
            if self._audio_sink is not None:
                self._audio_sink.resume()
            self._set_state(QMediaPlayer.PlaybackState.PlayingState)
            self._feed_timer.start()
            return

        if not self._source_url.isValid():
            return
        src_str = self._source_url.toLocalFile() if self._source_url.isLocalFile() else self._source_url.toString()
        if not src_str:
            return

        self.stop()
        self._gen_id += 1
        gen_id = self._gen_id
        sess = _AvSession(gen_id, src_str)
        self._session = sess
        self._has_audio = False
        self._audio_clock_base_ms = 0
        self._video_clock_base_ms = 0
        self._wall_start = time.monotonic()
        self._last_pos_ms = 0
        self._duration_ms = 0
        self._eof_reached = False
        self._set_state(QMediaPlayer.PlaybackState.PlayingState)
        self.mediaStatusChanged.emit(QMediaPlayer.MediaStatus.LoadingMedia)
        self._feed_timer.start()

        self._worker = threading.Thread(
            target=self._decode_loop,
            args=(sess,),
            daemon=True,
            name="niki_pyav",
        )
        self._worker.start()

    def pause(self):
        if self._state != QMediaPlayer.PlaybackState.PlayingState or self._session is None:
            return
        self._last_pos_ms = self._current_clock_ms()
        self._video_clock_base_ms = self._last_pos_ms
        self._session.pause_event.clear()
        if self._audio_sink is not None:
            self._audio_sink.suspend()
        self._set_state(QMediaPlayer.PlaybackState.PausedState)

    def stop(self):
        self._feed_timer.stop()
        self._gen_id += 1
        sess = self._session
        self._session = None
        worker = self._worker
        self._worker = None
        if sess is not None:
            sess.stop_event.set()
            sess.pause_event.set()
            with sess.pcm_lock:
                sess.pcm_queue.clear()
                sess.pcm_queued_bytes = 0
        if worker is not None and worker.is_alive() and worker is not threading.current_thread():
            worker.join(timeout=0.35)
        self._teardown_audio_sink()
        self._eof_reached = False
        self._last_pos_ms = 0
        self._set_state(QMediaPlayer.PlaybackState.StoppedState)

    def setPosition(self, pos_ms: int):
        sess = self._session
        if sess is None:
            return
        clamped = max(0, int(pos_ms))
        if self._duration_ms > 0:
            clamped = min(clamped, self._duration_ms)
        with sess.pcm_lock:
            sess.pcm_queue.clear()
            sess.pcm_queued_bytes = 0
        with sess.seek_lock:
            sess.seek_target_ms = clamped
        self._eof_reached = False
        self._reset_audio_sink(sess.gen_id, clamped)
        self.positionChanged.emit(clamped)

    def _decode_loop(self, sess: _AvSession):
        if not ensure_pyav_installed():
            self._internal_error.emit(sess.gen_id, "No se pudo instalar PyAV (av).")
            return
        import av

        container = None
        try:
            open_opts = {}
            if sess.url.startswith(("http://", "https://")):
                open_opts = {
                    "reconnect": "1",
                    "reconnect_streamed": "1",
                    "reconnect_delay_max": "3",
                    "user_agent": HTTP_UA,
                }
            try:
                container = av.open(sess.url, options=open_opts) if open_opts else av.open(sess.url)
            except Exception:
                if open_opts:
                    container = av.open(sess.url)
                else:
                    raise
            v_stream = next((s for s in container.streams if s.type == "video"), None)
            a_stream = next((s for s in container.streams if s.type == "audio"), None)
            if v_stream is None and a_stream is None:
                self._internal_error.emit(sess.gen_id, "El archivo no contiene pistas de audio ni video.")
                return

            if v_stream is not None:
                v_stream.thread_type = "AUTO"
                v_stream.thread_count = 0

            dur_ms = 0
            if container.duration and container.duration > 0:
                dur_ms = int(container.duration * 1000 // av.time_base)
            elif v_stream is not None and v_stream.duration and v_stream.time_base:
                dur_ms = int(float(v_stream.duration * v_stream.time_base) * 1000)
            elif a_stream is not None and a_stream.duration and a_stream.time_base:
                dur_ms = int(float(a_stream.duration * a_stream.time_base) * 1000)
            if dur_ms > 0:
                self._internal_duration.emit(sess.gen_id, dur_ms)

            target_rate = self._pick_audio_rate()
            resampler = None
            if a_stream is not None:
                self._has_audio = True
                self._internal_audio_ready.emit(sess.gen_id, target_rate)
                resampler = av.audio.resampler.AudioResampler(
                    format="s16",
                    layout="stereo",
                    rate=target_rate,
                )

            streams_to_demux = [s for s in (v_stream, a_stream) if s is not None]
            first_clock_synced = False
            max_pcm_bytes = target_rate * 4 // 2

            while not sess.stop_event.is_set():
                with sess.seek_lock:
                    seek_ms = sess.seek_target_ms
                    sess.seek_target_ms = None
                if seek_ms is not None:
                    container.seek(int(seek_ms) * 1000, backward=True, any_frame=False)
                    if resampler is not None:
                        resampler = av.audio.resampler.AudioResampler(
                            format="s16",
                            layout="stereo",
                            rate=target_rate,
                        )
                    first_clock_synced = False

                hit_eof = True
                for packet in container.demux(streams_to_demux):
                    if sess.stop_event.is_set():
                        hit_eof = False
                        break

                    with sess.seek_lock:
                        pending_seek = sess.seek_target_ms
                    if pending_seek is not None:
                        hit_eof = False
                        break

                    while not sess.pause_event.is_set() and not sess.stop_event.is_set():
                        with sess.seek_lock:
                            if sess.seek_target_ms is not None:
                                break
                        time.sleep(0.02)

                    if sess.stop_event.is_set():
                        hit_eof = False
                        break

                    with sess.seek_lock:
                        if sess.seek_target_ms is not None:
                            hit_eof = False
                            break

                    if packet.dts is None:
                        continue

                    if a_stream is not None and packet.stream == a_stream:
                        for a_frame in packet.decode():
                            if sess.stop_event.is_set():
                                break
                            if not first_clock_synced and a_frame.pts is not None and a_stream.time_base:
                                pts_ms = max(0, int(float(a_frame.pts * a_stream.time_base) * 1000))
                                self._internal_audio_reset.emit(sess.gen_id, pts_ms)
                                first_clock_synced = True
                            for out_f in resampler.resample(a_frame):
                                pcm = bytes(out_f.planes[0])
                                if not pcm:
                                    continue
                                while not sess.stop_event.is_set():
                                    with sess.seek_lock:
                                        if sess.seek_target_ms is not None:
                                            break
                                    with sess.pcm_lock:
                                        if sess.pcm_queued_bytes < max_pcm_bytes:
                                            sess.pcm_queue.append(pcm)
                                            sess.pcm_queued_bytes += len(pcm)
                                            break
                                    time.sleep(0.01)

                    elif v_stream is not None and packet.stream == v_stream:
                        for v_frame in packet.decode():
                            if sess.stop_event.is_set():
                                break
                            pts_ms = 0
                            if v_frame.pts is not None and v_stream.time_base:
                                pts_ms = max(0, int(float(v_frame.pts * v_stream.time_base) * 1000))
                            if not first_clock_synced and a_stream is None:
                                self._video_clock_base_ms = pts_ms
                                self._wall_start = time.monotonic()
                                first_clock_synced = True

                            clock_ms = self._current_clock_ms()
                            diff_ms = pts_ms - clock_ms
                            if diff_ms < -90:
                                continue
                            while diff_ms > 8 and not sess.stop_event.is_set():
                                with sess.seek_lock:
                                    if sess.seek_target_ms is not None:
                                        break
                                if not sess.pause_event.is_set():
                                    sess.pause_event.wait(timeout=0.05)
                                    continue
                                time.sleep(min(diff_ms / 1000.0, 0.025))
                                diff_ms = pts_ms - self._current_clock_ms()

                            if sess.stop_event.is_set():
                                break

                            src_w = v_frame.width
                            src_h = v_frame.height
                            max_w = 1280
                            if src_w > max_w and src_w > 0 and src_h > 0:
                                tw = max_w & ~1
                                th = max(2, int(round(src_h * (tw / float(src_w)))) & ~1)
                                rgb_frame = v_frame.reformat(width=tw, height=th, format="rgb24")
                            else:
                                tw = src_w
                                th = src_h
                                rgb_frame = v_frame.reformat(format="rgb24")

                            plane = rgb_frame.planes[0]
                            qimg = QImage(
                                bytes(plane),
                                tw,
                                th,
                                plane.line_size,
                                QImage.Format.Format_RGB888,
                            ).copy()
                            self.frameReady.emit(qimg)

                if hit_eof:
                    break

            if not sess.stop_event.is_set():
                self._internal_eof.emit(sess.gen_id)
        except Exception as exc:
            if not sess.stop_event.is_set():
                self._internal_error.emit(sess.gen_id, str(exc)[:180])
        finally:
            if container is not None:
                try:
                    container.close()
                except Exception:
                    pass


_VLC_INIT_LOCK = threading.Lock()
_VLC_MODULE = None
_VLC_DLL_HANDLES: list = []


def _is_valid_vlc_dir(path: Path) -> bool:
    return _deps_is_valid_vlc_dir(path)


def _find_vlc_dir() -> Path | None:
    vlc_dir, _src = _deps_locate_vlc_dir(include_system=True)
    return vlc_dir


def _install_portable_vlc_windows(status_cb=None) -> Path | None:
    def _cb(_key: str, _pct: int, msg: str):
        if status_cb:
            status_cb(msg)

    ok, _msg = _deps_install_vlc(progress_cb=_cb, force=False)
    if ok:
        vlc_dir, _src = _deps_locate_vlc_dir(include_system=False)
        if vlc_dir is not None:
            return vlc_dir
    return None


def ensure_vlc_ready(status_cb=None, force_reload: bool = False):
    global _VLC_MODULE
    with _VLC_INIT_LOCK:
        if _VLC_MODULE is not None and not force_reload:
            return _VLC_MODULE

        vlc_dir = _find_vlc_dir()
        if os.name == "nt" and vlc_dir is None:
            vlc_dir = _install_portable_vlc_windows(status_cb=status_cb)

        if os.name == "nt" and vlc_dir is not None:
            activate_vlc_env(vlc_dir)

        if force_reload:
            _VLC_MODULE = None
            sys.modules.pop("vlc", None)

        try:
            import vlc as _vlc_mod
            _VLC_MODULE = _vlc_mod
            return _VLC_MODULE
        except ImportError:
            if is_frozen():
                return None
            if status_cb:
                status_cb("Instalando python-vlc...")
            cmd = [sys.executable, "-m", "pip", "install", "--upgrade", "--progress-bar", "off", "python-vlc"]
            kwargs = {"capture_output": True, "text": True}
            kwargs.update(win_silent_subprocess_kwargs())
            proc = subprocess.run(cmd, **kwargs)
            if proc.returncode != 0:
                in_venv = sys.prefix != getattr(sys, "base_prefix", sys.prefix)
                if not in_venv:
                    proc = subprocess.run(
                        [sys.executable, "-m", "pip", "install", "--upgrade", "--user", "--progress-bar", "off", "python-vlc"],
                        **kwargs,
                    )
            importlib.invalidate_caches()
            if proc.returncode == 0:
                try:
                    import vlc as _vlc_mod
                    _VLC_MODULE = _vlc_mod
                    return _VLC_MODULE
                except OSError:
                    if os.name == "nt" and vlc_dir != _VLC_PORTABLE_DIR:
                        p_dir = _install_portable_vlc_windows(status_cb=status_cb)
                        if p_dir is not None:
                            p_str = str(p_dir)
                            os.environ["PYTHON_VLC_MODULE_PATH"] = p_str
                            os.environ["VLC_PLUGIN_PATH"] = str(p_dir / "plugins")
                            _ensure_bin_in_path(p_dir)
                            try:
                                _VLC_DLL_HANDLES.append(os.add_dll_directory(p_str))
                            except Exception:
                                pass
                            sys.modules.pop("vlc", None)
                            import vlc as _vlc_mod
                            _VLC_MODULE = _vlc_mod
                            return _VLC_MODULE
            return None
        except OSError:
            if os.name == "nt" and vlc_dir != _VLC_PORTABLE_DIR:
                p_dir = _install_portable_vlc_windows(status_cb=status_cb)
                if p_dir is not None:
                    p_str = str(p_dir)
                    os.environ["PYTHON_VLC_MODULE_PATH"] = p_str
                    os.environ["VLC_PLUGIN_PATH"] = str(p_dir / "plugins")
                    _ensure_bin_in_path(p_dir)
                    try:
                        _VLC_DLL_HANDLES.append(os.add_dll_directory(p_str))
                    except Exception:
                        pass
                    sys.modules.pop("vlc", None)
                    import vlc as _vlc_mod
                    _VLC_MODULE = _vlc_mod
                    return _VLC_MODULE
            return None


class VlcVideoWidget(QWidget):
    """Superficie nativa para libVLC acelerada por GPU: 0 bordes negros y esquinas redondeadas reales."""

    def __init__(self, parent=None, corner_radius: float = 22.0):
        super().__init__(parent)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setStyleSheet("background-color: transparent; border: none;")
        self.surface = QWidget(self)
        self.surface.setAttribute(Qt.WidgetAttribute.WA_NativeWindow, True)
        self.surface.setAttribute(Qt.WidgetAttribute.WA_DontCreateNativeAncestors, True)
        self.surface.setStyleSheet("background-color: #000000; border: none;")
        self._corner_radius = float(corner_radius)
        self._fullscreen = False
        self._aspect_w = 16.0
        self._aspect_h = 9.0
        self._last_mask_key = (0, 0, 0.0)
        self._apply_fit_and_mask()

    def native_win_id(self) -> int:
        return int(self.surface.winId())

    def overlay_anchor_widget(self) -> QWidget:
        return self.surface

    def corner_radius(self) -> float:
        return 0.0 if self._fullscreen else self._corner_radius

    def set_corner_radius(self, radius: float):
        r = max(0.0, float(radius))
        if abs(self._corner_radius - r) > 0.25:
            self._corner_radius = r
            if not self._fullscreen:
                self._apply_fit_and_mask()

    def reset_video_aspect(self):
        self._aspect_w = 16.0
        self._aspect_h = 9.0
        self._apply_fit_and_mask()

    def set_video_aspect(self, vw: int, vh: int):
        if vw > 0 and vh > 0:
            self._aspect_w = float(vw)
            self._aspect_h = float(vh)
            self._apply_fit_and_mask()

    def set_fullscreen_mode(self, enabled: bool):
        self._fullscreen = bool(enabled)
        if self._fullscreen:
            self.setStyleSheet("background-color: #000000; border: none;")
        else:
            self.setStyleSheet("background-color: transparent; border: none;")
        self._apply_fit_and_mask()

    def _flush_win32_region(self):
        if os.name != "nt":
            return
        try:
            user32 = ctypes.windll.user32
            user32.SetWindowRgn.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_bool]
            user32.SetWindowRgn.restype = ctypes.c_int
            hwnd = ctypes.c_void_p(int(self.surface.winId()))
            user32.SetWindowRgn(hwnd, ctypes.c_void_p(0), False)
        except Exception:
            pass

    def _apply_fit_and_mask(self):
        rw = self.width()
        rh = self.height()
        if rw <= 2 or rh <= 2:
            return
        if self._fullscreen:
            target = QRect(0, 0, rw, rh)
            if self.surface.geometry() != target:
                self.surface.setGeometry(target)
            if self._last_mask_key != (0, 0, 0.0):
                self.surface.clearMask()
                self._flush_win32_region()
                self._last_mask_key = (0, 0, 0.0)
            return
        scale = min(rw / max(1.0, self._aspect_w), rh / max(1.0, self._aspect_h))
        dw = max(2, int(round(self._aspect_w * scale)))
        dh = max(2, int(round(self._aspect_h * scale)))
        dx = max(0, (rw - dw) // 2)
        dy = max(0, (rh - dh) // 2)
        target = QRect(dx, dy, dw, dh)
        if self.surface.geometry() != target:
            self.surface.setGeometry(target)
        mask_key = (dw, dh, self._corner_radius)
        if mask_key != self._last_mask_key:
            self._last_mask_key = mask_key
            self.surface.setMask(make_rounded_mask(dw, dh, self._corner_radius))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._apply_fit_and_mask()


class VlcAudioOutput:
    def __init__(self, player: "VlcMediaPlayer"):
        self._player = player
        self._volume = 0.85
        self._muted = False

    def setVolume(self, vol: float):
        self._volume = max(0.0, min(1.0, float(vol)))
        self._player._apply_audio_volume()

    def setMuted(self, muted: bool):
        self._muted = bool(muted)
        self._player._apply_audio_volume()

    def isMuted(self) -> bool:
        return self._muted


class _LocalAvMuxServer:
    """Muxer loopback 127.0.0.1 con ffmpeg -c copy -> MKV único para libVLC (elimina bug #2904 de :input-slave=)."""

    def __init__(self):
        self._lock = threading.Lock()
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._port = 0
        self._sessions: dict[str, dict] = {}
        self._active_procs: dict[str, subprocess.Popen] = {}
        self._req_counter = 0

    def ensure_started(self) -> int:
        with self._lock:
            if self._server is not None and self._port > 0:
                return self._port
            owner = self

            class _MuxHandler(BaseHTTPRequestHandler):
                protocol_version = "HTTP/1.1"

                def log_message(self, _format, *_args):
                    pass

                def do_GET(self):
                    parsed = urllib.parse.urlparse(self.path)
                    qs = urllib.parse.parse_qs(parsed.query)
                    token = (qs.get("tok") or [""])[0]
                    if not token:
                        self.send_response(404)
                        self.end_headers()
                        return
                    sess = owner._get_session(token)
                    if sess is None:
                        self.send_response(404)
                        self.end_headers()
                        return
                    try:
                        seek_s = max(0.0, float((qs.get("ss") or ["0"])[0]))
                    except (TypeError, ValueError):
                        seek_s = 0.0

                    ffmpeg_exe = str(sess.get("ffmpeg_exe") or "")
                    v_url = str(sess.get("v_url") or "")
                    a_url = str(sess.get("a_url") or "")
                    v_ua = str(sess.get("v_ua") or HTTP_UA)
                    a_ua = str(sess.get("a_ua") or HTTP_UA)
                    if not (ffmpeg_exe and v_url and a_url and Path(ffmpeg_exe).is_file()):
                        self.send_response(500)
                        self.end_headers()
                        return

                    cmd: list[str] = [
                        ffmpeg_exe,
                        "-nostdin",
                        "-loglevel", "error",
                        "-probesize", "1000000",
                        "-analyzeduration", "1000000",
                        "-user_agent", v_ua,
                        "-reconnect", "1",
                        "-reconnect_streamed", "1",
                        "-reconnect_delay_max", "2",
                    ]
                    if seek_s >= 0.5:
                        cmd.extend(["-ss", f"{seek_s:.3f}"])
                    cmd.extend([
                        "-i", v_url,
                        "-user_agent", a_ua,
                        "-reconnect", "1",
                        "-reconnect_streamed", "1",
                        "-reconnect_delay_max", "2",
                    ])
                    if seek_s >= 0.5:
                        cmd.extend(["-ss", f"{seek_s:.3f}"])
                    cmd.extend([
                        "-i", a_url,
                        "-map", "0:v:0",
                        "-map", "1:a:0",
                        "-fflags", "+genpts",
                        "-c", "copy",
                        "-avoid_negative_ts", "make_zero",
                        "-max_interleave_delta", "0",
                    ])
                    cmd.extend(["-f", "matroska", "-"])

                    kwargs: dict = {
                        "stdout": subprocess.PIPE,
                        "stderr": subprocess.DEVNULL,
                        "bufsize": 65536,
                    }
                    kwargs.update(win_silent_subprocess_kwargs())

                    proc = None
                    try:
                        proc = subprocess.Popen(cmd, **kwargs)
                        owner._register_proc(token, proc)
                        self.send_response(200)
                        self.send_header("Content-Type", "video/x-matroska")
                        self.send_header("Cache-Control", "no-store")
                        self.send_header("Connection", "close")
                        self.end_headers()
                        stdout = proc.stdout
                        if stdout is not None:
                            while not stdout.closed:
                                chunk = stdout.read(65536)
                                if not chunk:
                                    break
                                self.wfile.write(chunk)
                    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError, ValueError):
                        pass
                    finally:
                        owner._unregister_and_kill_proc(token, proc)
                        if proc is not None and proc.stdout is not None:
                            try:
                                proc.stdout.close()
                            except Exception:
                                pass

            srv = ThreadingHTTPServer(("127.0.0.1", 0), _MuxHandler)
            srv.daemon_threads = True
            self._server = srv
            self._port = int(srv.server_address[1])
            self._thread = threading.Thread(target=srv.serve_forever, daemon=True, name="niki_av_mux")
            self._thread.start()
            return self._port

    def _get_session(self, token: str) -> dict | None:
        with self._lock:
            return self._sessions.get(token)

    def _register_proc(self, token: str, proc: subprocess.Popen):
        old_proc = None
        with self._lock:
            old_proc = self._active_procs.pop(token, None)
            self._active_procs[token] = proc
        if old_proc is not None and old_proc is not proc:
            self._kill_proc(old_proc)

    def _unregister_and_kill_proc(self, token: str, proc: subprocess.Popen | None):
        with self._lock:
            if proc is not None and self._active_procs.get(token) is proc:
                self._active_procs.pop(token, None)
        if proc is not None:
            self._kill_proc(proc)

    @staticmethod
    def _kill_proc(proc: subprocess.Popen):
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=0.35)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=0.2)
                except Exception:
                    pass

    def create_stream_url(
        self,
        ffmpeg_exe: str,
        v_url: str,
        a_url: str,
        v_ua: str,
        a_ua: str,
        seek_ms: int = 0,
    ) -> tuple[str, str]:
        port = self.ensure_started()
        self.stop_all_procs()
        with self._lock:
            self._req_counter += 1
            token = f"s{self._req_counter}_{int(time.monotonic() * 1000)}"
            self._sessions.clear()
            self._sessions[token] = {
                "ffmpeg_exe": ffmpeg_exe,
                "v_url": v_url,
                "a_url": a_url,
                "v_ua": v_ua,
                "a_ua": a_ua,
            }
        seek_s = max(0.0, int(seek_ms) / 1000.0)
        return token, f"http://127.0.0.1:{port}/stream.mkv?tok={token}&ss={seek_s:.3f}"

    def stop_token(self, token: str):
        if not token:
            return
        with self._lock:
            proc = self._active_procs.pop(token, None)
            self._sessions.pop(token, None)
        if proc is not None:
            self._kill_proc(proc)

    def stop_all_procs(self):
        with self._lock:
            procs = list(self._active_procs.values())
            self._active_procs.clear()
        for p in procs:
            self._kill_proc(p)

    def shutdown(self):
        self.stop_all_procs()
        with self._lock:
            srv = self._server
            self._server = None
            self._port = 0
            self._sessions.clear()
        if srv is not None:
            try:
                srv.shutdown()
                srv.server_close()
            except Exception:
                pass


class VlcMediaPlayer(QObject):
    """Reproductor nativo basado en libVLC (aceleración GPU, 0% lag y 0% crash 0xC0000409)."""

    positionChanged = pyqtSignal(int)
    durationChanged = pyqtSignal(int)
    playbackStateChanged = pyqtSignal(object)
    mediaStatusChanged = pyqtSignal(object)
    errorOccurred = pyqtSignal(object, str)
    statusMessage = pyqtSignal(str)
    bufferingChanged = pyqtSignal(int)
    videoReady = pyqtSignal()
    videoSizeChanged = pyqtSignal(int, int)

    _internal_bootstrap_done = pyqtSignal(int, bool, str)
    _internal_end_reached = pyqtSignal(int)
    _internal_vlc_error = pyqtSignal(int)
    _internal_buffering = pyqtSignal(int, int)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._source_url = QUrl()
        self._state = QMediaPlayer.PlaybackState.StoppedState
        self._audio_out: VlcAudioOutput | None = None
        self._video_widget: VlcVideoWidget | None = None
        self._vlc = None
        self._instance = None
        self._mp = None
        self._em = None
        self._gen_id = 0
        self._slave_audio_url = ""
        self._pending_resume_ms: int | None = None
        self._pending_resume_attempts = 0
        self._pending_resume_deadline = 0.0
        self._pending_start_paused = False
        self._last_pos_ms = -1
        self._last_good_pos_ms = 0
        self._last_dur_ms = -1
        self._last_video_size = (0, 0)
        self._bootstrapping = False
        self._video_ready_emitted = False

        self._audio_recheck_until = 0.0
        self._mux_server = _LocalAvMuxServer()
        self._mux_token = ""
        self._mux_active = False
        self._mux_offset_ms = 0
        self._known_duration_ms = 0
        self._stopping_thread: threading.Thread | None = None
        self._pending_start_after_stop = False
        self._stop_wait_ticks = 0
        self._stop_wait_timer = QTimer(self)
        self._stop_wait_timer.setInterval(25)
        self._stop_wait_timer.timeout.connect(self._on_stop_wait_tick)

        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(340 if LOW_END_PC else 260)
        self._poll_timer.timeout.connect(self._on_poll)

        self._internal_bootstrap_done.connect(self._on_bootstrap_done, Qt.ConnectionType.QueuedConnection)
        self._internal_end_reached.connect(self._on_vlc_end, Qt.ConnectionType.QueuedConnection)
        self._internal_vlc_error.connect(self._on_vlc_error, Qt.ConnectionType.QueuedConnection)
        self._internal_buffering.connect(self._on_vlc_buffering, Qt.ConnectionType.QueuedConnection)

    def setAudioOutput(self, out: VlcAudioOutput | None):
        self._audio_out = out
        self._apply_audio_volume()

    def setVideoOutput(self, widget):
        if isinstance(widget, VlcVideoWidget):
            self._video_widget = widget
            self._attach_video_handle()

    def videoOutput(self):
        return self._video_widget

    def setVideoSink(self, _sink):
        pass

    def videoSink(self):
        return None

    def source(self) -> QUrl:
        return self._source_url

    def playbackState(self):
        return self._state

    def _set_state(self, new_state):
        if self._state != new_state:
            self._state = new_state
            self.playbackStateChanged.emit(new_state)

    def _attach_video_handle(self):
        if self._mp is None or self._video_widget is None:
            return
        wid = self._video_widget.native_win_id()
        if not wid:
            return
        if sys.platform.startswith("win"):
            self._mp.set_hwnd(wid)
        elif sys.platform == "darwin":
            self._mp.set_nsobject(wid)
        else:
            self._mp.set_xwindow(wid)

    def reset_video_viewport(self):
        if self._mp is None:
            return
        try:
            self._mp.video_set_aspect_ratio(None)
            self._mp.video_set_scale(0)
        except Exception:
            pass

    def _apply_audio_volume(self):
        if self._mp is None or self._audio_out is None:
            return
        try:
            self._mp.audio_set_mute(bool(self._audio_out.isMuted()))
            self._mp.audio_set_volume(int(round(self._audio_out._volume * 100)))
        except Exception:
            pass

    def reload_vlc(self):
        """Force re-detection of libVLC from %APPDATA%\\niki\\bin\\vlc\\ without restarting."""
        self._poll_timer.stop()
        self._stop_wait_timer.stop()
        self._pending_start_after_stop = False
        self._gen_id += 1
        mp = self._mp
        em = self._em
        inst = self._instance
        self._mp = None
        self._em = None
        self._instance = None
        self._release_mp_async(mp, self._vlc, em, instance=inst, release_instance=True)
        self._vlc = None
        self._bootstrapping = False

    def _ensure_vlc_player_objects(self) -> bool:
        if self._mp is not None:
            return True
        if self._vlc is None:
            return False
        if os.name == "nt":
            plugin_path = os.environ.get("VLC_PLUGIN_PATH", "").strip()
            if not plugin_path or not Path(plugin_path).is_dir():
                vlc_dir = _find_vlc_dir()
                if vlc_dir is not None and (vlc_dir / "plugins").is_dir():
                    os.environ["VLC_PLUGIN_PATH"] = str(vlc_dir / "plugins")
                elif plugin_path:
                    os.environ.pop("VLC_PLUGIN_PATH", None)
        args = [
            "--no-video-title-show",
            "--quiet",
            "--avcodec-hw=any",
            "--drop-late-frames",
            "--skip-frames",
            f"--network-caching={'1200' if LOW_END_PC else '750'}",
            f"--file-caching={'500' if LOW_END_PC else '250'}",
        ]
        if LOW_END_PC:
            args.append("--avcodec-threads=2")
        self._instance = self._vlc.Instance(*args)
        if self._instance is None:
            return False
        self._mp = self._instance.media_player_new()
        if self._mp is None:
            return False
        try:
            self._mp.video_set_key_input(False)
            self._mp.video_set_mouse_input(False)
        except Exception:
            pass
        self._em = self._mp.event_manager()
        self._em.event_attach(self._vlc.EventType.MediaPlayerEndReached, self._cb_end)
        self._em.event_attach(self._vlc.EventType.MediaPlayerEncounteredError, self._cb_err)
        self._em.event_attach(self._vlc.EventType.MediaPlayerBuffering, self._cb_buf)
        self._attach_video_handle()
        self._apply_audio_volume()
        return True

    def _cb_end(self, _event):
        self._internal_end_reached.emit(self._gen_id)

    def _cb_err(self, _event):
        self._internal_vlc_error.emit(self._gen_id)

    def _cb_buf(self, event):
        try:
            pct = int(round(float(event.u.new_cache)))
        except Exception:
            pct = 0
        self._internal_buffering.emit(self._gen_id, max(0, min(100, pct)))

    def _on_vlc_buffering(self, gen_id: int, pct: int):
        if gen_id != self._gen_id:
            return
        self.bufferingChanged.emit(pct)

    def _on_vlc_end(self, gen_id: int):
        if gen_id != self._gen_id:
            return
        self._poll_timer.stop()
        if self._last_dur_ms > 0:
            self.positionChanged.emit(self._last_dur_ms)
        self._set_state(QMediaPlayer.PlaybackState.StoppedState)
        self.mediaStatusChanged.emit(QMediaPlayer.MediaStatus.EndOfMedia)

    def _on_vlc_error(self, gen_id: int):
        if gen_id != self._gen_id:
            return
        src = self._source_url.toString() if self._source_url.isValid() else ""
        mc = re.search(r"[?&]c=([^&]+)", src)
        mi = re.search(r"[?&]itag=([^&]+)", src)
        mai = re.search(r"[?&]itag=([^&]+)", self._slave_audio_url or "")
        print(
            f"[Niki] VLC error | c={mc.group(1) if mc else '?'} "
            f"| v_itag={mi.group(1) if mi else '?'} "
            f"| a_itag={mai.group(1) if mai else 'none'} "
            f"| has_slave={bool(self._slave_audio_url)}"
        )
        self._poll_timer.stop()
        self._set_state(QMediaPlayer.PlaybackState.StoppedState)
        self.errorOccurred.emit(QMediaPlayer.Error.ResourceError, "VLC no pudo reproducir este medio.")

    def _on_poll(self):
        if self._mp is None or self._vlc is None:
            return
        try:
            st = self._mp.get_state()
            if st == self._vlc.State.Playing:
                was_playing = self._state == QMediaPlayer.PlaybackState.PlayingState
                self._set_state(QMediaPlayer.PlaybackState.PlayingState)
                if not was_playing:
                    self._apply_audio_volume()
            elif st == self._vlc.State.Paused:
                self._set_state(QMediaPlayer.PlaybackState.PausedState)

            dur = int(self._mp.get_length() or 0)
            if self._mux_active and self._known_duration_ms > 0:
                dur = self._known_duration_ms
            if dur > 0 and dur != self._last_dur_ms:
                self._last_dur_ms = dur
                self.durationChanged.emit(dur)

            raw_pos = int(self._mp.get_time() or 0)
            if self._mux_active:
                pos = -1 if raw_pos < 0 else (self._mux_offset_ms + raw_pos)
            else:
                pos = raw_pos
            if (self._pending_resume_ms is None or self._pending_resume_ms <= 0) and pos >= 0 and pos != self._last_pos_ms:
                self._last_pos_ms = pos
                if pos > 0:
                    self._last_good_pos_ms = pos
                self.positionChanged.emit(pos)

            try:
                sz = self._mp.video_get_size(0)
                if isinstance(sz, (tuple, list)) and len(sz) == 2:
                    vw, vh = int(sz[0] or 0), int(sz[1] or 0)
                    if vw > 0 and vh > 0 and (vw, vh) != self._last_video_size:
                        self._last_video_size = (vw, vh)
                        self.videoSizeChanged.emit(vw, vh)
            except Exception:
                pass

            has_v = False
            try:
                has_v = int(self._mp.has_vout() or 0) > 0
            except Exception:
                has_v = False

            if self._pending_resume_ms is not None and self._pending_resume_ms > 0:
                if st == self._vlc.State.Playing and dur > 0 and (has_v or pos > 80):
                    resume_target = min(int(self._pending_resume_ms), max(0, dur - 1000))
                    now_m = time.monotonic()
                    if abs(pos - resume_target) <= 2500:
                        self._pending_resume_ms = None
                        self._pending_resume_attempts = 0
                        if self._pending_start_paused:
                            self._pending_start_paused = False
                            try:
                                self._mp.set_pause(1)
                                self._set_state(QMediaPlayer.PlaybackState.PausedState)
                            except Exception:
                                pass
                    elif now_m > self._pending_resume_deadline or self._pending_resume_attempts >= 8:
                        self._pending_resume_ms = None
                        self._pending_resume_attempts = 0
                        if self._pending_start_paused:
                            self._pending_start_paused = False
                            try:
                                self._mp.set_pause(1)
                                self._set_state(QMediaPlayer.PlaybackState.PausedState)
                            except Exception:
                                pass
                    else:
                        seekable = True
                        try:
                            seekable = bool(self._mp.is_seekable())
                        except Exception:
                            seekable = True
                        if seekable or self._pending_resume_attempts >= 2:
                            self._pending_resume_attempts += 1
                            try:
                                self._mp.set_time(resume_target)
                                self._last_pos_ms = resume_target
                                self._last_good_pos_ms = resume_target
                                self.positionChanged.emit(resume_target)
                                if self._slave_audio_url:
                                    self._audio_recheck_until = now_m + 2.5
                            except Exception:
                                pass

            elif self._pending_start_paused and st == self._vlc.State.Playing and (has_v or pos > 60):
                self._pending_start_paused = False
                try:
                    self._mp.set_pause(1)
                    self._set_state(QMediaPlayer.PlaybackState.PausedState)
                except Exception:
                    pass

            if self._slave_audio_url and self._audio_recheck_until > 0.0 and st == self._vlc.State.Playing:
                if time.monotonic() <= self._audio_recheck_until:
                    try:
                        if int(self._mp.audio_get_track()) == -1:
                            for entry in (self._mp.audio_get_track_description() or []):
                                if isinstance(entry, (tuple, list)) and len(entry) >= 1 and int(entry[0]) != -1:
                                    self._mp.audio_set_track(int(entry[0]))
                                    self._apply_audio_volume()
                                    self._audio_recheck_until = 0.0
                                    break
                    except Exception:
                        pass
                else:
                    self._audio_recheck_until = 0.0

            if not self._video_ready_emitted and st == self._vlc.State.Playing:
                if has_v or pos > 40:
                    self._video_ready_emitted = True
                    self.videoReady.emit()
        except Exception:
            pass

    def _release_mp_async(
        self,
        mp,
        vlc_mod,
        em,
        instance=None,
        release_instance: bool = False,
        mp_audio=None,
        detach_hwnd: bool = False,
    ):
        if em is not None and vlc_mod is not None:
            try:
                em.event_detach(vlc_mod.EventType.MediaPlayerEndReached)
                em.event_detach(vlc_mod.EventType.MediaPlayerEncounteredError)
                em.event_detach(vlc_mod.EventType.MediaPlayerBuffering)
            except Exception:
                pass
        if mp_audio is not None:
            try:
                mp_audio.audio_set_mute(True)
            except Exception:
                pass
        if mp is not None:
            try:
                mp.audio_set_mute(True)
            except Exception:
                pass

        if mp is None and mp_audio is None and not (release_instance and instance is not None):
            return None

        def _worker():
            if mp_audio is not None:
                try:
                    mp_audio.stop()
                except Exception:
                    pass
                try:
                    mp_audio.release()
                except Exception:
                    pass
            if mp is not None:
                try:
                    mp.stop()
                except Exception:
                    pass
                if detach_hwnd:
                    try:
                        if sys.platform.startswith("win"):
                            mp.set_hwnd(0)
                        elif sys.platform == "darwin":
                            mp.set_nsobject(0)
                        else:
                            mp.set_xwindow(0)
                    except Exception:
                        pass
                try:
                    mp.release()
                except Exception:
                    pass
            if release_instance and instance is not None:
                try:
                    instance.release()
                except Exception:
                    pass

        t = threading.Thread(target=_worker, daemon=True, name="niki_vlc_stop")
        self._stopping_thread = t
        t.start()
        return t

    def _on_stop_wait_tick(self):
        if not self._pending_start_after_stop:
            self._stop_wait_timer.stop()
            return
        self._stop_wait_ticks += 1
        t = self._stopping_thread
        if t is None or not t.is_alive() or self._stop_wait_ticks >= 48:
            self._stop_wait_timer.stop()
            self._pending_start_after_stop = False
            self._launch_current_source_now()

    def _start_current_source(self):
        if not self._source_url.isValid():
            return
        t = self._stopping_thread
        if t is not None and t.is_alive():
            self._pending_start_after_stop = True
            self._stop_wait_ticks = 0
            if not self._stop_wait_timer.isActive():
                self._stop_wait_timer.start()
            return
        self._launch_current_source_now()

    def _find_ffmpeg_exe_path(self) -> str:
        ff_dir = find_ffmpeg_dir()
        if not ff_dir:
            return ""
        exe = Path(ff_dir) / _ffmpeg_exe_name()
        return str(exe) if exe.is_file() else ""

    def _launch_current_source_now(self):
        if not self._source_url.isValid() or not self._ensure_vlc_player_objects():
            return
        src_str = self._source_url.toLocalFile() if self._source_url.isLocalFile() else self._source_url.toString()
        if not src_str:
            return
        self._last_pos_ms = self._mux_offset_ms if self._mux_active else -1
        self._last_dur_ms = self._known_duration_ms if (self._mux_active and self._known_duration_ms > 0) else -1
        self._last_video_size = (0, 0)
        self._video_ready_emitted = False
        self._audio_recheck_until = 0.0
        self._poll_timer.setInterval(180)

        use_local_mux = False
        play_url = src_str
        ffmpeg_exe = ""
        if self._slave_audio_url and src_str.startswith(("http://", "https://")) and self._slave_audio_url.startswith(("http://", "https://")):
            ffmpeg_exe = self._find_ffmpeg_exe_path()
            if ffmpeg_exe:
                v_ua = get_stream_user_agent(src_str, HTTP_UA)
                a_ua = get_stream_user_agent(self._slave_audio_url, HTTP_UA)
                try:
                    self._mux_token, play_url = self._mux_server.create_stream_url(
                        ffmpeg_exe,
                        src_str,
                        self._slave_audio_url,
                        v_ua,
                        a_ua,
                        seek_ms=self._mux_offset_ms,
                    )
                    use_local_mux = True
                    if self._known_duration_ms > 0:
                        self._last_dur_ms = self._known_duration_ms
                        self.durationChanged.emit(self._known_duration_ms)
                except Exception:
                    use_local_mux = False
                    play_url = src_str

        self._mux_active = use_local_mux
        media = self._instance.media_new(play_url)
        if use_local_mux:
            media.add_option(":network-caching=500")
        else:
            if src_str.startswith(("http://", "https://")):
                stream_ua = get_stream_user_agent(src_str, HTTP_UA)
                media.add_option(f":http-user-agent={stream_ua}")
                media.add_option(":http-reconnect")
                media.add_option(":network-caching=1500" if self._slave_audio_url else ":network-caching=800")
            if self._slave_audio_url:
                media.add_option(f":input-slave={self._slave_audio_url}")

        self._mp.set_media(media)
        media.release()
        self._attach_video_handle()
        self._apply_audio_volume()
        self._mp.play()
        self._set_state(QMediaPlayer.PlaybackState.PlayingState)
        self._poll_timer.start()

    def _on_bootstrap_done(self, gen_id: int, ok: bool, msg: str):
        self._bootstrapping = False
        if gen_id != self._gen_id:
            return
        if not ok or self._vlc is None:
            self._set_state(QMediaPlayer.PlaybackState.StoppedState)
            self.errorOccurred.emit(QMediaPlayer.Error.ResourceError, msg or "No se pudo inicializar libVLC.")
            return
        self._start_current_source()

    def current_playback_ms(self) -> int:
        if self._mp is not None:
            try:
                raw_pos = int(self._mp.get_time() or -1)
                if raw_pos >= 0:
                    pos = (self._mux_offset_ms + raw_pos) if self._mux_active else raw_pos
                    if pos >= 0:
                        return pos
            except Exception:
                pass
        if self._last_pos_ms > 0:
            return int(self._last_pos_ms)
        return max(0, int(self._last_good_pos_ms or 0))

    def setSource(self, url: QUrl, resume_ms: int = 0, start_paused: bool = False):
        self.stop()
        self._slave_audio_url = ""
        res_ms = int(resume_ms) if int(resume_ms or 0) > 400 else 0
        self._pending_resume_ms = res_ms if res_ms > 0 else None
        self._pending_resume_attempts = 0
        self._pending_resume_deadline = (time.monotonic() + 9.0) if res_ms > 0 else 0.0
        self._pending_start_paused = bool(start_paused)
        self._mux_offset_ms = 0
        self._known_duration_ms = 0
        self._mux_active = False
        self._source_url = QUrl(url) if url is not None else QUrl()

    def setSourcePair(
        self,
        video_url: QUrl,
        audio_url: str = "",
        resume_ms: int = 0,
        duration_ms: int = 0,
        start_paused: bool = False,
    ):
        self.stop()
        self._slave_audio_url = str(audio_url or "").strip()
        self._known_duration_ms = max(0, int(duration_ms or 0))
        res_ms = int(resume_ms) if int(resume_ms or 0) > 400 else 0
        self._pending_start_paused = bool(start_paused)
        if self._slave_audio_url and self._find_ffmpeg_exe_path():
            self._mux_offset_ms = res_ms
            self._last_good_pos_ms = res_ms
            self._pending_resume_ms = None
            self._pending_resume_attempts = 0
            self._pending_resume_deadline = 0.0
        else:
            self._mux_offset_ms = 0
            self._pending_resume_ms = res_ms if res_ms > 0 else None
            self._pending_resume_attempts = 0
            self._pending_resume_deadline = (time.monotonic() + 9.0) if res_ms > 0 else 0.0
        self._mux_active = False
        self._source_url = QUrl(video_url) if video_url is not None else QUrl()

    def play(self):
        if self._mp is not None and self._vlc is not None and self._state == QMediaPlayer.PlaybackState.PausedState:
            self._mp.set_pause(0)
            self._set_state(QMediaPlayer.PlaybackState.PlayingState)
            self._poll_timer.start()
            return

        if not self._source_url.isValid():
            return

        self._gen_id += 1
        gen_id = self._gen_id
        if self._vlc is None:
            if self._bootstrapping:
                return
            self._bootstrapping = True
            self._set_state(QMediaPlayer.PlaybackState.PlayingState)

            def _worker():
                mod = ensure_vlc_ready(status_cb=self.statusMessage.emit)
                self._vlc = mod
                ok = mod is not None
                err = "" if ok else "Instala VLC Media Player o revisa tu conexión para descargar libVLC."
                self._internal_bootstrap_done.emit(gen_id, ok, err)

            threading.Thread(target=_worker, daemon=True, name="niki_vlc_init").start()
            return

        self._start_current_source()

    def pause(self):
        if self._mp is None or self._state != QMediaPlayer.PlaybackState.PlayingState:
            return
        self._poll_timer.stop()
        self._mp.set_pause(1)
        self._set_state(QMediaPlayer.PlaybackState.PausedState)

    def stop(self):
        self._poll_timer.stop()
        self._poll_timer.setInterval(180)
        self._stop_wait_timer.stop()
        self._pending_start_after_stop = False
        self._audio_recheck_until = 0.0
        self._gen_id += 1
        self._last_pos_ms = -1
        self._last_dur_ms = -1
        old_tok = self._mux_token
        self._mux_token = ""
        self._mux_active = False
        if old_tok:
            self._mux_server.stop_token(old_tok)
        mp = self._mp
        em = self._em
        self._mp = None
        self._em = None
        if mp is not None:
            self._release_mp_async(mp, self._vlc, em, detach_hwnd=False)
        self._set_state(QMediaPlayer.PlaybackState.StoppedState)

    def setPosition(self, pos_ms: int):
        if not self._source_url.isValid():
            return
        clamped = max(0, int(pos_ms))
        dur_ref = self._known_duration_ms if (self._mux_active and self._known_duration_ms > 0) else self._last_dur_ms
        if dur_ref > 0:
            clamped = min(clamped, max(0, dur_ref - 500))
        if self._mux_active:
            old_tok = self._mux_token
            self._mux_token = ""
            if old_tok:
                self._mux_server.stop_token(old_tok)
            self._poll_timer.stop()
            self._stop_wait_timer.stop()
            self._gen_id += 1
            self._mux_offset_ms = clamped
            self._last_pos_ms = clamped
            self.positionChanged.emit(clamped)
            mp = self._mp
            em = self._em
            self._mp = None
            self._em = None
            if mp is not None:
                self._release_mp_async(mp, self._vlc, em, detach_hwnd=False)
            self._set_state(QMediaPlayer.PlaybackState.PlayingState)
            self._pending_start_after_stop = True
            self._stop_wait_ticks = 0
            self._stop_wait_timer.start()
            return
        if self._mp is None:
            return
        st = self._mp.get_state() if self._vlc is not None else None
        ready = (
            self._vlc is not None
            and st in (self._vlc.State.Playing, self._vlc.State.Paused)
            and self._last_dur_ms > 0
            and self._video_ready_emitted
        )
        if not ready:
            self._pending_resume_ms = clamped
            self._last_pos_ms = clamped
            self.positionChanged.emit(clamped)
            return
        try:
            self._mp.set_time(clamped)
            self._last_pos_ms = clamped
            self.positionChanged.emit(clamped)
            if self._slave_audio_url:
                self._audio_recheck_until = time.monotonic() + 2.5
        except Exception:
            pass

    def shutdown(self):
        self._poll_timer.stop()
        self._stop_wait_timer.stop()
        self._pending_start_after_stop = False
        self._audio_recheck_until = 0.0
        self._gen_id += 1
        self._mux_token = ""
        self._mux_active = False
        self._mux_server.shutdown()
        mp = self._mp
        em = self._em
        inst = self._instance
        self._mp = None
        self._em = None
        self._instance = None
        self._video_widget = None
        self._audio_out = None
        t = self._release_mp_async(
            mp,
            self._vlc,
            em,
            instance=inst,
            release_instance=True,
            detach_hwnd=True,
        )
        if t is None:
            t = self._stopping_thread
        if t is not None and t.is_alive():
            deadline = time.monotonic() + 0.45
            while t.is_alive() and time.monotonic() < deadline:
                QApplication.processEvents()
                time.sleep(0.01)


class FittedVideoContainer(QWidget):
    """Contenedor acelerado por GPU (QVideoWidget zero-copy): estable en 4K VP9/H.264 sin WA_TranslucentBackground ni setMask."""

    def __init__(self, parent=None, corner_radius: float = 20.0):
        super().__init__(parent)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setStyleSheet("background-color: transparent; border: none;")
        self.native_video = QVideoWidget(self)
        self.native_video.setAspectRatioMode(Qt.AspectRatioMode.KeepAspectRatio)
        self.native_video.setStyleSheet("background-color: #000000; border: none; margin: 0px; padding: 0px;")

        self._corner_radius = float(corner_radius)
        self._fullscreen = False
        self._video_w = 0
        self._video_h = 0

        try:
            sink = self.native_video.videoSink()
            if sink is not None:
                sink.videoSizeChanged.connect(
                    self._on_video_size_changed,
                    Qt.ConnectionType.QueuedConnection,
                )
        except Exception:
            pass

    def reset_video_size(self):
        self._video_w = 0
        self._video_h = 0
        self._fit_child()

    def set_corner_radius(self, radius: float):
        r = max(0.0, float(radius))
        if abs(self._corner_radius - r) > 0.25:
            self._corner_radius = r
            if not self._fullscreen:
                self._fit_child()

    def set_fullscreen_mode(self, enabled: bool):
        self._fullscreen = bool(enabled)
        if self._fullscreen:
            self.setStyleSheet("background-color: #000000; border: none;")
        else:
            self.setStyleSheet("background-color: transparent; border: none;")
        QTimer.singleShot(0, self._fit_child)

    def _on_video_size_changed(self, size):
        if size is None or not size.isValid():
            return
        w = int(size.width())
        h = int(size.height())
        if w > 0 and h > 0 and (w != self._video_w or h != self._video_h):
            self._video_w = w
            self._video_h = h
            QTimer.singleShot(0, self._fit_child)

    def _fit_child(self):
        rw = self.width()
        rh = self.height()
        if rw <= 2 or rh <= 2:
            return
        if self._fullscreen:
            self.native_video.setGeometry(0, 0, rw, rh)
            self.native_video.clearMask()
            return

        if self._video_w > 0 and self._video_h > 0:
            scale = min(rw / float(self._video_w), rh / float(self._video_h))
            dw = max(2, int(round(self._video_w * scale)))
            dh = max(2, int(round(self._video_h * scale)))
        else:
            scale = min(rw / 16.0, rh / 9.0)
            dw = max(2, int(round(16.0 * scale)))
            dh = max(2, int(round(9.0 * scale)))
        dx = max(0, (rw - dw) // 2)
        dy = max(0, (rh - dh) // 2)
        self.native_video.setGeometry(dx, dy, dw, dh)
        self.native_video.setMask(make_rounded_mask(dw, dh, self._corner_radius))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit_child()


# =============================================================================
#  DIÁLOGOS (DESCARGA, INSPECTOR JSON, AÑADIR FUENTE, AJUSTES)
# =============================================================================

class DownloadDialog(QDialog):
    def __init__(
        self,
        media_info: dict,
        palette: dict,
        downloads_dir: Path | None = None,
        parent=None,
    ):
        super().__init__(parent)
        self.setWindowTitle("Descargar — Niki")
        self.setModal(True)
        self._palette = palette
        self._music_dir = get_music_downloads_dir()
        self._video_dir = get_video_downloads_dir()
        self._ffmpeg_worker: FfmpegInstallThread | None = None
        self._formats_worker: MediaFormatsThread | None = None
        self.chosen_mode = "audio" if media_info.get("kind") == "music" else "video"
        self._downloads_dir = self._music_dir if self.chosen_mode == "audio" else self._video_dir
        self.chosen_url = media_info.get("download_query") or media_info.get("url", "")
        self.chosen_format_spec = ""
        self.chosen_audio_codec = "mp3"
        self.chosen_audio_quality = "0"
        self.ffmpeg_dir = find_ffmpeg_dir()
        self._video_options = _build_default_video_options(bool(self.ffmpeg_dir))
        self._audio_options = _build_default_audio_options(bool(self.ffmpeg_dir))
        self._last_analyzed_url = ""
        self.cached_raw_info: dict | None = None

        _content = QWidget()
        layout = QVBoxLayout(_content)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(11)

        header = QHBoxLayout()
        header.setSpacing(12)
        badge = QLabel()
        badge.setFixedSize(44, 44)
        badge.setPixmap(make_badge_pixmap("download", palette["primary"], palette["on_primary"], 44, 15))
        header.addWidget(badge)
        tcol = QVBoxLayout()
        tcol.setSpacing(2)
        title_lbl = QLabel("Descargar contenido")
        title_lbl.setStyleSheet("font-size: 18px; font-weight: 700;")
        self.sub_lbl = QLabel(media_info.get("title") or "Contenido multimedia")
        self.sub_lbl.setWordWrap(True)
        self.sub_lbl.setStyleSheet(f"font-size: 12px; color: {palette['on_surface_variant']};")
        tcol.addWidget(title_lbl)
        tcol.addWidget(self.sub_lbl)
        header.addLayout(tcol, 1)
        layout.addLayout(header)

        layout.addWidget(QLabel("URL o consulta de descarga"))
        url_row = QHBoxLayout()
        url_row.setSpacing(8)
        self.url_input = QLineEdit(self.chosen_url)
        self.url_input.setProperty("class", "M3Input")
        self.url_input.returnPressed.connect(self._start_formats_fetch)
        url_row.addWidget(self.url_input, 1)
        self.analyze_btn = QPushButton("Analizar")
        self.analyze_btn.setProperty("class", "OutlineBtn")
        self.analyze_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.analyze_btn.clicked.connect(self._start_formats_fetch)
        url_row.addWidget(self.analyze_btn)
        layout.addLayout(url_row)

        layout.addWidget(QLabel("¿Qué deseas descargar?"))
        mode_row = QHBoxLayout()
        mode_row.setSpacing(10)
        self.video_btn = QPushButton("  Video")
        self.video_btn.setProperty("class", "FilterChip")
        self.video_btn.setCheckable(True)
        self.video_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.video_btn.setIcon(make_icon("movie", palette["on_surface"], 18))

        self.audio_btn = QPushButton("  Audio")
        self.audio_btn.setProperty("class", "FilterChip")
        self.audio_btn.setCheckable(True)
        self.audio_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.audio_btn.setIcon(make_icon("music_note", palette["on_surface"], 18))

        self.video_btn.setChecked(self.chosen_mode == "video")
        self.audio_btn.setChecked(self.chosen_mode == "audio")
        group = QButtonGroup(self)
        group.addButton(self.video_btn)
        group.addButton(self.audio_btn)
        self.video_btn.clicked.connect(lambda: self._on_mode_changed("video"))
        self.audio_btn.clicked.connect(lambda: self._on_mode_changed("audio"))
        mode_row.addWidget(self.video_btn)
        mode_row.addWidget(self.audio_btn)
        layout.addLayout(mode_row)

        layout.addWidget(QLabel("Calidad y resolución"))
        self.quality_combo = QComboBox()
        self.quality_combo.setProperty("class", "M3Input")
        self.quality_combo.setCursor(Qt.CursorShape.PointingHandCursor)
        layout.addWidget(self.quality_combo)

        self.formats_progress = QProgressBar()
        self.formats_progress.setRange(0, 0)
        self.formats_progress.setTextVisible(False)
        self.formats_progress.setObjectName("LoadProgress")
        self.formats_progress.hide()
        layout.addWidget(self.formats_progress)

        self.formats_status_lbl = QLabel("Preparando lista de calidades...")
        self.formats_status_lbl.setWordWrap(True)
        self.formats_status_lbl.setStyleSheet(f"font-size: 11px; color: {palette['on_surface_variant']};")
        layout.addWidget(self.formats_status_lbl)

        info_banner = QFrame()
        info_banner.setObjectName("InfoBanner")
        ilay = QVBoxLayout(info_banner)
        ilay.setContentsMargins(14, 10, 14, 10)
        ilay.setSpacing(6)
        self.dest_lbl = QLabel()
        self.dest_lbl.setWordWrap(True)
        self.dest_lbl.setStyleSheet(f"color: {palette['on_primary_container']}; font-size: 11px;")
        ilay.addWidget(self.dest_lbl)

        self.ffmpeg_progress = QProgressBar()
        self.ffmpeg_progress.setRange(0, 100)
        self.ffmpeg_progress.setValue(0)
        self.ffmpeg_progress.setTextVisible(False)
        self.ffmpeg_progress.setObjectName("LoadProgress")
        self.ffmpeg_progress.hide()
        ilay.addWidget(self.ffmpeg_progress)

        self.retry_ffmpeg_btn = QPushButton("Reintentar instalación de ffmpeg")
        self.retry_ffmpeg_btn.setProperty("class", "OutlineBtn")
        self.retry_ffmpeg_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.retry_ffmpeg_btn.clicked.connect(self._start_ffmpeg_install)
        self.retry_ffmpeg_btn.hide()
        ilay.addWidget(self.retry_ffmpeg_btn, alignment=Qt.AlignmentFlag.AlignLeft)
        layout.addWidget(info_banner)

        btns = QHBoxLayout()
        open_dir_btn = QPushButton("  Abrir carpeta")
        open_dir_btn.setProperty("class", "OutlineBtn")
        open_dir_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        open_dir_btn.setIcon(make_icon("folder_open", palette["on_surface"], 16))
        open_dir_btn.clicked.connect(
            lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(self._downloads_dir.resolve())))
        )
        btns.addWidget(open_dir_btn)
        btns.addStretch()

        cancel_btn = QPushButton("Cancelar")
        cancel_btn.setProperty("class", "OutlineBtn")
        cancel_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        cancel_btn.clicked.connect(self.reject)

        self.go_btn = QPushButton("Descargar ahora")
        self.go_btn.setProperty("class", "FilledBtn")
        self.go_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.go_btn.clicked.connect(self._confirm)
        btns.addWidget(cancel_btn)
        btns.addWidget(self.go_btn)
        layout.addLayout(btns)
        _make_dialog_responsive(self, _content, preferred_w=540, preferred_h=520, parent=parent)

        self._refresh_quality_combo()
        if self.ffmpeg_dir:
            self.dest_lbl.setText(
                f"Destino: {self._downloads_dir}\n"
                f"ffmpeg listo ({self.ffmpeg_dir}): MP4 en la resolución que elijas o audio MP3 / original."
            )
            if self.chosen_url:
                QTimer.singleShot(80, self._start_formats_fetch)
            else:
                self.formats_status_lbl.setText("Introduce una URL válida y pulsa Analizar.")
        else:
            self.dest_lbl.setText(
                f"Destino: {self._downloads_dir}\n"
                "ffmpeg no encontrado. Instalando automáticamente en tu perfil (solo ocurre una vez)..."
            )
            self.ffmpeg_progress.setRange(0, 0)
            self.ffmpeg_progress.show()
            self.go_btn.setEnabled(False)
            self.analyze_btn.setEnabled(False)
            self.formats_status_lbl.setText("Esperando a que finalice la instalación de ffmpeg...")
            QTimer.singleShot(150, self._start_ffmpeg_install)

    def _on_mode_changed(self, mode: str):
        self.chosen_mode = mode
        self._downloads_dir = self._music_dir if mode == "audio" else self._video_dir
        if self.ffmpeg_dir:
            self.dest_lbl.setText(
                f"Destino: {self._downloads_dir}\n"
                f"ffmpeg listo ({self.ffmpeg_dir}): MP4 en la resolución que elijas o audio MP3 / original."
            )
        else:
            self.dest_lbl.setText(
                f"Destino: {self._downloads_dir}\n"
                "ffmpeg no encontrado. Instalando automáticamente en tu perfil (solo ocurre una vez)..."
            )
        self._refresh_quality_combo()

    def _refresh_quality_combo(self):
        options = self._audio_options if self.chosen_mode == "audio" else self._video_options
        prev_label = self.quality_combo.currentText()
        self.quality_combo.clear()
        for opt in options:
            self.quality_combo.addItem(opt["label"], opt)
        if prev_label:
            idx = self.quality_combo.findText(prev_label)
            if idx >= 0:
                self.quality_combo.setCurrentIndex(idx)

    def _detach_formats_worker(self):
        worker = self._formats_worker
        if worker is None:
            return
        self._formats_worker = None
        try:
            worker.formats_ready.disconnect(self._on_formats_ready)
        except Exception:
            pass
        try:
            worker.requestInterruption()
        except Exception:
            pass
        if worker.isRunning():
            try:
                worker.setParent(None)
            except Exception:
                pass
            _PENDING_FORMAT_WORKERS.append(worker)
            worker.finished.connect(
                lambda w=worker: (
                    _PENDING_FORMAT_WORKERS.remove(w) if w in _PENDING_FORMAT_WORKERS else None,
                    w.deleteLater(),
                )
            )
        else:
            worker.deleteLater()

    def _start_formats_fetch(self):
        url = self.url_input.text().strip()
        if not (url.startswith(("http://", "https://")) or url.startswith("ytsearch")):
            self.formats_status_lbl.setText("Introduce una URL válida (http/https) y pulsa Analizar.")
            return
        self._detach_formats_worker()
        self._last_analyzed_url = url
        self.cached_raw_info = None
        self.analyze_btn.setEnabled(False)
        self.formats_progress.show()
        self.formats_status_lbl.setText("Consultando resoluciones y calidades disponibles...")
        worker = MediaFormatsThread(url, self.ffmpeg_dir, None)
        worker.formats_ready.connect(self._on_formats_ready)
        self._formats_worker = worker
        worker.start()

    def _on_formats_ready(self, ok: bool, payload: dict, message: str):
        if payload.get("url") and payload.get("url") != self._last_analyzed_url:
            return
        self.formats_progress.hide()
        self.analyze_btn.setEnabled(True)
        raw_info = payload.get("raw_info")
        self.cached_raw_info = raw_info if (ok and isinstance(raw_info, dict)) else None
        if payload.get("title"):
            self.sub_lbl.setText(payload["title"])
        self._video_options = payload.get("video_options") or _build_default_video_options(bool(self.ffmpeg_dir))
        self._audio_options = payload.get("audio_options") or _build_default_audio_options(bool(self.ffmpeg_dir))
        self._refresh_quality_combo()
        self.formats_status_lbl.setText(message)
        self.formats_status_lbl.setStyleSheet(
            f"font-size: 11px; color: {self._palette['primary'] if ok else self._palette['on_surface_variant']}; font-weight: {'600' if ok else '400'};"
        )
        self._detach_formats_worker()

    def _start_ffmpeg_install(self):
        if self._ffmpeg_worker and self._ffmpeg_worker.isRunning():
            return
        self.retry_ffmpeg_btn.hide()
        self.ffmpeg_progress.setRange(0, 100)
        self.ffmpeg_progress.setValue(0)
        self.ffmpeg_progress.show()
        self.go_btn.setEnabled(False)
        self.analyze_btn.setEnabled(False)
        self._ffmpeg_worker = FfmpegInstallThread(self)
        self._ffmpeg_worker.progress_updated.connect(self._on_ffmpeg_progress)
        self._ffmpeg_worker.finished_result.connect(self._on_ffmpeg_finished)
        self._ffmpeg_worker.start()

    def _on_ffmpeg_progress(self, pct: int, text: str):
        self.ffmpeg_progress.setValue(max(0, min(pct, 100)))
        self.dest_lbl.setText(f"Destino: {self._downloads_dir}\n{text}")

    def _on_ffmpeg_finished(self, ok: bool, ffmpeg_dir: str, msg: str):
        self.ffmpeg_progress.hide()
        self.go_btn.setEnabled(True)
        self.analyze_btn.setEnabled(True)
        if ok:
            self.ffmpeg_dir = ffmpeg_dir
            self._video_options = _build_default_video_options(True)
            self._audio_options = _build_default_audio_options(True)
            self._refresh_quality_combo()
            self.dest_lbl.setText(
                f"Destino: {self._downloads_dir}\n"
                f"ffmpeg listo ({self.ffmpeg_dir}): MP4 en la resolución que elijas o audio MP3 / original."
            )
            self.formats_status_lbl.setText("ffmpeg listo. Consultando calidades disponibles...")
        else:
            self.retry_ffmpeg_btn.show()
            self.dest_lbl.setText(f"Destino: {self._downloads_dir}\n{msg}")
            self.formats_status_lbl.setText("Sin ffmpeg; buscando formatos directos compatibles...")
        self._start_formats_fetch()

    def _confirm(self):
        url = self.url_input.text().strip()
        if not (url.startswith(("http://", "https://")) or url.startswith("ytsearch")):
            QMessageBox.warning(self, "URL no válida", "Introduce una URL válida que empiece con http:// o https://.")
            return
        if url != self._last_analyzed_url:
            self.cached_raw_info = None
        self.chosen_url = url
        self.chosen_mode = "audio" if self.audio_btn.isChecked() else "video"
        selected = self.quality_combo.currentData()
        if isinstance(selected, dict):
            self.chosen_format_spec = str(selected.get("format_spec") or "")
            self.chosen_audio_codec = str(selected.get("audio_codec") or "mp3")
            self.chosen_audio_quality = str(selected.get("audio_quality") or "0")
        self._detach_formats_worker()
        self.accept()

    def reject(self):
        self._detach_formats_worker()
        super().reject()

    def closeEvent(self, event):
        if self._ffmpeg_worker and self._ffmpeg_worker.isRunning():
            event.ignore()
            return
        self._detach_formats_worker()
        super().closeEvent(event)


class JsonInspectorDialog(QDialog):
    import_requested = pyqtSignal(dict)

    def __init__(self, payload: dict | None, palette: dict, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Inspector JSON — Niki")
        self.setModal(True)
        self._payload = payload or {
            "schema": JSON_SCHEMA_VERSION,
            "query": "",
            "platform": "custom",
            "count": 0,
            "items": [],
        }

        _content = QWidget()
        layout = QVBoxLayout(_content)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(10)

        title = QLabel("Respuesta JSON estructurada")
        title.setStyleSheet("font-size: 18px; font-weight: 700;")
        layout.addWidget(title)

        sub = QLabel(
            "Copia, exporta o importa cualquier archivo .json para mostrar sus resultados "
            "y miniaturas directamente en Niki."
        )
        sub.setWordWrap(True)
        sub.setStyleSheet(f"font-size: 12px; color: {palette['on_surface_variant']};")
        layout.addWidget(sub)

        self.viewer = QTextEdit()
        self.viewer.setObjectName("JsonViewer")
        self.viewer.setPlainText(json.dumps(self._payload, indent=2, ensure_ascii=False))
        layout.addWidget(self.viewer, 1)

        btns = QHBoxLayout()
        copy_btn = QPushButton("Copiar JSON")
        copy_btn.setProperty("class", "OutlineBtn")
        copy_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        copy_btn.clicked.connect(lambda: (QApplication.clipboard().setText(self.viewer.toPlainText()), QMessageBox.information(self, "Copiado", "JSON copiado al portapapeles.")))

        export_btn = QPushButton("Exportar .json")
        export_btn.setProperty("class", "OutlineBtn")
        export_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        export_btn.clicked.connect(self._export_json)

        import_btn = QPushButton("Importar archivo .json")
        import_btn.setProperty("class", "TonalBtn")
        import_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        import_btn.clicked.connect(self._import_file)

        apply_btn = QPushButton("Cargar texto JSON")
        apply_btn.setProperty("class", "FilledBtn")
        apply_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        apply_btn.clicked.connect(self._apply_text)

        btns.addWidget(copy_btn)
        btns.addWidget(export_btn)
        btns.addWidget(import_btn)
        btns.addStretch()
        btns.addWidget(apply_btn)
        layout.addLayout(btns)
        _make_dialog_responsive(self, _content, preferred_w=700, preferred_h=560, parent=parent)

    def _export_json(self):
        path, _ = QFileDialog.getSaveFileName(self, "Exportar JSON", "niki_resultados.json", "Archivos JSON (*.json)")
        if not path:
            return
        Path(path).write_text(self.viewer.toPlainText(), encoding="utf-8")
        QMessageBox.information(self, "Exportado", f"Guardado en:\n{path}")

    def _import_file(self):
        path, _ = QFileDialog.getOpenFileName(self, "Importar JSON", "", "Archivos JSON (*.json)")
        if not path:
            return
        try:
            raw = json.loads(Path(path).read_text(encoding="utf-8"))
            self.import_requested.emit(parse_json_payload(raw, query=Path(path).stem))
            self.accept()
        except Exception as exc:
            QMessageBox.warning(self, "Error al leer JSON", f"Archivo JSON inválido:\n{exc}")

    def _apply_text(self):
        try:
            raw = json.loads(self.viewer.toPlainText())
            self.import_requested.emit(parse_json_payload(raw))
            self.accept()
        except Exception as exc:
            QMessageBox.warning(self, "JSON inválido", f"Revisa la sintaxis:\n{exc}")


class AddSourceDialog(QDialog):
    def __init__(self, palette: dict, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Añadir fuente JSON")
        self.setModal(True)
        self._chosen_color = "#0B57D0"
        self.result_source = None

        _content = QWidget()
        layout = QVBoxLayout(_content)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(11)

        title = QLabel("Nueva fuente JSON para Niki")
        title.setStyleSheet("font-size: 18px; font-weight: 700;")
        layout.addWidget(title)

        sub = QLabel(
            "Conecta tu propia API JSON (usa {q} para la búsqueda y {limit} opcional) "
            "o la ruta de un archivo .json local."
        )
        sub.setWordWrap(True)
        sub.setStyleSheet(f"color: {palette['on_surface_variant']}; font-size: 12px;")
        layout.addWidget(sub)

        layout.addWidget(QLabel("Nombre"))
        self.name_input = QLineEdit()
        self.name_input.setProperty("class", "M3Input")
        self.name_input.setPlaceholderText("Ej. Mi Servidor Música")
        layout.addWidget(self.name_input)

        layout.addWidget(QLabel("Endpoint API JSON o archivo local .json"))
        self.endpoint_input = QLineEdit()
        self.endpoint_input.setProperty("class", "M3Input")
        self.endpoint_input.setPlaceholderText("https://miapi.com/search?q={q}&limit={limit}")
        layout.addWidget(self.endpoint_input)

        row = QHBoxLayout()
        col_cat = QVBoxLayout()
        col_cat.addWidget(QLabel("Categoría"))
        self.cat_combo = QComboBox()
        self.cat_combo.setProperty("class", "M3Input")
        self.cat_combo.addItems(["Música", "Video"])
        col_cat.addWidget(self.cat_combo)
        row.addLayout(col_cat, 2)

        col_color = QVBoxLayout()
        col_color.addWidget(QLabel("Color"))
        self.color_btn = QPushButton("Elegir color")
        self.color_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.color_btn.setStyleSheet(
            f"background-color: {self._chosen_color}; color: white; border: none; "
            "border-radius: 14px; padding: 8px 12px; font-weight: 600;"
        )
        self.color_btn.clicked.connect(self._pick_color)
        col_color.addWidget(self.color_btn)
        row.addLayout(col_color, 1)
        layout.addLayout(row)

        btns = QHBoxLayout()
        btns.addStretch()
        cancel_btn = QPushButton("Cancelar")
        cancel_btn.setProperty("class", "OutlineBtn")
        cancel_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        cancel_btn.clicked.connect(self.reject)
        save_btn = QPushButton("Guardar fuente")
        save_btn.setProperty("class", "FilledBtn")
        save_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        save_btn.clicked.connect(self._save)
        btns.addWidget(cancel_btn)
        btns.addWidget(save_btn)
        layout.addLayout(btns)
        _make_dialog_responsive(self, _content, preferred_w=470, preferred_h=440, parent=parent)

    def _pick_color(self):
        color = QColorDialog.getColor(QColor(self._chosen_color), self, "Color de la fuente")
        if color.isValid():
            self._chosen_color = color.name()
            self.color_btn.setStyleSheet(
                f"background-color: {self._chosen_color}; color: white; border: none; "
                "border-radius: 14px; padding: 8px 12px; font-weight: 600;"
            )

    def _save(self):
        name = self.name_input.text().strip()
        endpoint = self.endpoint_input.text().strip()
        if not name or not endpoint:
            QMessageBox.warning(self, "Datos incompletos", "Introduce un nombre y un endpoint o archivo JSON.")
            return
        cat = self.cat_combo.currentText()
        src_id = "custom_" + "".join(ch.lower() for ch in name if ch.isalnum())[:14] + f"_{int(datetime.datetime.now().timestamp())}"
        short = name if len(name) <= 10 else name[:9] + "…"
        self.result_source = {
            "id": src_id,
            "name": short,
            "full_name": name,
            "engine": "custom_json",
            "endpoint": endpoint,
            "category": cat,
            "color": self._chosen_color,
            "icon": "code",
            "description": endpoint,
            "custom": True,
        }
        self.accept()


class SettingsDialog(QDialog):
    theme_changed = pyqtSignal(str)
    accent_changed = pyqtSignal(str)
    limit_changed = pyqtSignal(int)
    stream_quality_changed = pyqtSignal(str)
    media_backend_changed = pyqtSignal(str)
    download_sound_changed = pyqtSignal(bool)
    clear_cache_requested = pyqtSignal()
    open_deps_requested = pyqtSignal()

    def __init__(self, config: ConfigManager, palette: dict, parent=None):
        super().__init__(parent)
        self.config = config
        self.setWindowTitle("Ajustes — Niki")
        self.setModal(True)

        _content = QWidget()
        layout = QVBoxLayout(_content)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(12)

        title = QLabel("Personalización Material You")
        title.setStyleSheet("font-size: 19px; font-weight: 700;")
        layout.addWidget(title)

        layout.addWidget(QLabel("Tema"))
        theme_row = QHBoxLayout()
        light_btn = QPushButton("  Modo Claro")
        light_btn.setProperty("class", "FilterChip")
        light_btn.setCheckable(True)
        light_btn.setChecked(config.data["theme"] == "light")
        light_btn.setIcon(make_icon("sun", palette["on_surface"], 18))
        light_btn.clicked.connect(lambda: self.theme_changed.emit("light"))

        dark_btn = QPushButton("  Modo Oscuro")
        dark_btn.setProperty("class", "FilterChip")
        dark_btn.setCheckable(True)
        dark_btn.setChecked(config.data["theme"] == "dark")
        dark_btn.setIcon(make_icon("moon", palette["on_surface"], 18))
        dark_btn.clicked.connect(lambda: self.theme_changed.emit("dark"))

        tgroup = QButtonGroup(self)
        tgroup.addButton(light_btn)
        tgroup.addButton(dark_btn)
        theme_row.addWidget(light_btn)
        theme_row.addWidget(dark_btn)
        layout.addLayout(theme_row)

        layout.addWidget(QLabel("Color dinámico (Android Pixel)"))
        accent_grid = QGridLayout()
        accent_grid.setSpacing(8)
        for idx, (key, info) in enumerate(ACCENT_PRESETS.items()):
            btn = QPushButton(info["label"])
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            selected = config.data["accent"] == key
            if key == "blackpink":
                border = "2px solid #FF98C9" if selected else "1px solid #FF4FA3"
                btn.setStyleSheet(
                    f"background-color: #000000; color: #FF6EB4; border: {border}; "
                    "border-radius: 15px; padding: 8px 10px; font-size: 11px; font-weight: 800; letter-spacing: 0.6px;"
                )
            else:
                border = f"2px solid {palette['on_surface']}" if selected else "1px solid transparent"
                btn.setStyleSheet(
                    f"background-color: {info['swatch']}; color: white; border: {border}; "
                    "border-radius: 15px; padding: 8px 10px; font-size: 11px; font-weight: 700;"
                )
            btn.clicked.connect(lambda _, k=key: (self.accent_changed.emit(k), self.accept()))
            accent_grid.addWidget(btn, idx // 3, idx % 3)
        layout.addLayout(accent_grid)

        layout.addWidget(QLabel("Calidad de reproducción por defecto"))
        q_combo = QComboBox()
        q_combo.setProperty("class", "M3Input")
        for label, key in (
            ("Video 4K 2160p · 60fps", "2160p60"),
            ("Video 4K 2160p", "2160p"),
            ("Video 2K 1440p · 60fps", "1440p60"),
            ("Video 2K 1440p", "1440p"),
            ("Video 1080p Full HD · 60fps", "1080p60"),
            ("Video 1080p Full HD (por defecto)", "1080p"),
            ("Video 720p HD · 60fps", "720p60"),
            ("Video 720p HD", "720p"),
            ("Video 480p (bajo consumo)", "480p"),
            ("Video 360p (ultra fluido)", "360p"),
            ("Solo Audio HD (mínima RAM/CPU)", "audio"),
        ):
            q_combo.addItem(label, key)
        current_q = str(config.data.get("stream_quality", "1080p"))
        if current_q == "auto":
            current_q = "1080p"
        q_idx = q_combo.findData(current_q)
        q_combo.setCurrentIndex(max(0, q_idx))
        q_combo.currentIndexChanged.connect(lambda: self.stream_quality_changed.emit(str(q_combo.currentData())))
        layout.addWidget(q_combo)

        layout.addWidget(QLabel("Resultados por búsqueda"))
        limit_combo = QComboBox()
        limit_combo.setProperty("class", "M3Input")
        limit_combo.addItem("Todos los resultados disponibles", 0)
        for n in (20, 40, 60, 100):
            limit_combo.addItem(f"Hasta {n} resultados", n)
        idx = limit_combo.findData(int(config.data.get("results_per_search", 0)))
        limit_combo.setCurrentIndex(max(0, idx))
        limit_combo.currentIndexChanged.connect(lambda: self.limit_changed.emit(int(limit_combo.currentData())))
        layout.addWidget(limit_combo)

        layout.addWidget(QLabel("Motor de reproducción (requiere reiniciar)"))
        backend_combo = QComboBox()
        backend_combo.setProperty("class", "M3Input")
        backend_combo.addItem("Automático (VLC nativo con aceleración GPU)", "auto")
        backend_combo.addItem("VLC (libVLC directo)", "vlc")
        backend_combo.addItem("PyAV (FFmpeg software)", "pyav")
        backend_combo.addItem("FFmpeg (Qt6 por defecto)", "ffmpeg")
        if os.name == "nt":
            backend_combo.addItem("Windows Media Foundation (Qt6)", "windows")
        cur_b = str(config.data.get("media_backend", "auto")).lower()
        b_idx = backend_combo.findData(cur_b)
        backend_combo.setCurrentIndex(max(0, b_idx))
        backend_combo.currentIndexChanged.connect(
            lambda: self.media_backend_changed.emit(str(backend_combo.currentData()))
        )
        layout.addWidget(backend_combo)

        sound_row = QHBoxLayout()
        sound_row.setSpacing(10)
        sound_chk = QCheckBox("Sonido elegante MIDI al finalizar descargas")
        sound_chk.setChecked(bool(config.data.get("download_sound", True)))
        sound_chk.setCursor(Qt.CursorShape.PointingHandCursor)
        sound_chk.stateChanged.connect(lambda _: self.download_sound_changed.emit(sound_chk.isChecked()))
        sound_row.addWidget(sound_chk, 1)

        test_sound_btn = QPushButton("  Probar sonido")
        test_sound_btn.setProperty("class", "OutlineBtn")
        test_sound_btn.setIcon(make_icon("music_note", palette["on_surface"], 15))
        test_sound_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        test_sound_btn.clicked.connect(lambda: play_download_complete_midi(int(config.data.get("volume", 85)), force=True))
        sound_row.addWidget(test_sound_btn)
        layout.addLayout(sound_row)

        note = QFrame()
        note.setObjectName("InfoBanner")
        nlay = QVBoxLayout(note)
        nlay.setContentsMargins(14, 10, 14, 10)
        nlabel = QLabel(
            "Cliente 100% nativo en PyQt6: sin Chromium, sin navegador embebido y sin anuncios. "
            "Búsquedas en JSON, miniaturas cacheadas en LRU y reproducción integrada."
        )
        nlabel.setWordWrap(True)
        nlabel.setStyleSheet(f"color: {palette['on_primary_container']}; font-size: 11px;")
        nlay.addWidget(nlabel)
        layout.addWidget(note)

        bottom = QHBoxLayout()
        clear_btn = QPushButton("Limpiar caché")
        clear_btn.setProperty("class", "OutlineBtn")
        clear_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        clear_btn.clicked.connect(self.clear_cache_requested.emit)
        bottom.addWidget(clear_btn)
        deps_btn = QPushButton("Instalar dependencias")
        deps_btn.setProperty("class", "TonalBtn")
        deps_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        deps_btn.clicked.connect(lambda: (self.open_deps_requested.emit(), self.accept()))
        bottom.addWidget(deps_btn)
        bottom.addStretch()
        close_btn = QPushButton("Listo")
        close_btn.setProperty("class", "FilledBtn")
        close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        close_btn.clicked.connect(self.accept)
        bottom.addWidget(close_btn)
        layout.addLayout(bottom)
        _make_dialog_responsive(self, _content, preferred_w=520, preferred_h=600, parent=parent)


# =============================================================================
#  VENTANA PRINCIPAL — CLIENTE NATIVO ANDROID MATERIAL DESIGN 3
# =============================================================================

def _ms_to_clock(ms: int) -> str:
    sec = max(0, ms // 1000)
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h > 0 else f"{m}:{s:02d}"


class ClickJumpSlider(QSlider):
    """QSlider con salto instantáneo al clic, arrastre suave y circulito vectorial anti-aliased."""
    seek_started = pyqtSignal()
    seek_preview = pyqtSignal(int)
    seek_committed = pyqtSignal(int)
    seek_cancelled = pyqtSignal()

    def __init__(self, orientation=Qt.Orientation.Horizontal, parent=None, edge_pad: float = 9.0):
        super().__init__(orientation, parent)
        self._dragging = False
        self._hovered = False
        self._edge_pad = float(edge_pad)
        self._sleek_enabled = False
        self._fill_color = QColor("#A8C7FA")
        self._hover_color = QColor("#C2E7FF")
        self._track_color = QColor(255, 255, 255, 82)
        self._thumb_color = QColor("#FFFFFF")
        self._ring_color: QColor | None = None
        self._track_h = 4.0
        self._thumb_r = 6.0
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)

    def set_sleek_theme(
        self,
        fill_hex: str,
        hover_hex: str,
        track_rgba: tuple[int, int, int, int] = (255, 255, 255, 82),
        thumb_hex: str | None = None,
        ring_hex: str | None = None,
        track_h: float = 4.0,
        thumb_r: float = 6.0,
        edge_pad: float | None = None,
    ):
        self._sleek_enabled = True
        self._fill_color = QColor(fill_hex)
        self._hover_color = QColor(hover_hex)
        self._track_color = QColor(*track_rgba)
        self._thumb_color = QColor(thumb_hex if thumb_hex else fill_hex)
        self._ring_color = QColor(ring_hex) if ring_hex else None
        self._track_h = float(track_h)
        self._thumb_r = float(thumb_r)
        if edge_pad is not None:
            self._edge_pad = float(edge_pad)
        self.setStyleSheet("background: transparent; border: none;")
        self.update()

    def _value_from_x(self, x: float) -> int:
        lo = self.minimum()
        hi = self.maximum()
        if hi <= lo:
            return lo
        w = float(max(1, self.width()))
        pad = min(self._edge_pad, w * 0.25)
        span_px = max(1.0, w - pad * 2.0)
        ratio = max(0.0, min(1.0, (float(x) - pad) / span_px))
        if self.invertedAppearance():
            ratio = 1.0 - ratio
        return int(round(lo + ratio * (hi - lo)))

    def enterEvent(self, event):
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            if self.maximum() > self.minimum():
                self._dragging = True
                val = self._value_from_x(event.position().x())
                self.seek_started.emit()
                self.setValue(val)
                self.seek_preview.emit(val)
                self.update()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._dragging and (event.buttons() & Qt.MouseButton.LeftButton):
            if self.maximum() > self.minimum():
                val = self._value_from_x(event.position().x())
                self.setValue(val)
                self.seek_preview.emit(val)
                self.update()
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self._dragging:
            self._dragging = False
            if self.maximum() > self.minimum():
                val = self._value_from_x(event.position().x())
                self.setValue(val)
                self.seek_committed.emit(val)
            else:
                self.seek_cancelled.emit()
            self.update()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def paintEvent(self, event):
        if not self._sleek_enabled:
            super().paintEvent(event)
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        w = float(self.width())
        h = float(self.height())
        if w < 4.0 or h < 4.0:
            painter.end()
            return

        active = self._hovered or self._dragging
        pad = min(self._edge_pad, w * 0.25)
        span_px = max(1.0, w - pad * 2.0)
        lo = self.minimum()
        hi = self.maximum()
        if hi > lo:
            ratio = max(0.0, min(1.0, (float(self.value()) - lo) / float(hi - lo)))
        else:
            ratio = 0.0
        if self.invertedAppearance():
            ratio = 1.0 - ratio

        cx = pad + ratio * span_px
        cy = h * 0.5
        th = self._track_h + (1.6 if active else 0.0)
        tr = th * 0.5

        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(self._track_color)
        painter.drawRoundedRect(QRectF(pad, cy - tr, span_px, th), tr, tr)

        fill_w = max(0.0, cx - pad)
        if fill_w > 0.5:
            painter.setBrush(self._hover_color if active else self._fill_color)
            painter.drawRoundedRect(QRectF(pad, cy - tr, fill_w, th), tr, tr)

        r = self._thumb_r + (1.5 if active else 0.0)
        if active:
            halo = QColor(self._hover_color)
            halo.setAlpha(68)
            painter.setBrush(halo)
            hr = r + 4.5
            painter.drawEllipse(QRectF(cx - hr, cy - hr, hr * 2.0, hr * 2.0))

        painter.setBrush(self._hover_color if active else self._thumb_color)
        if self._ring_color is not None:
            painter.setPen(QPen(self._ring_color, 1.5))
        else:
            painter.setPen(Qt.PenStyle.NoPen)
        painter.drawEllipse(QRectF(cx - r, cy - r, r * 2.0, r * 2.0))
        painter.end()


def make_initial_avatar(name: str, bg_hex: str, size: int = 42) -> QPixmap:
    pm = QPixmap(size, size)
    pm.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pm)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor(bg_hex))
    painter.drawEllipse(0, 0, size, size)
    letter = (name or "?").strip()[:1].upper() or "?"
    font = QFont(painter.font())
    font.setPointSize(max(11, int(size * 0.40)))
    font.setBold(True)
    painter.setFont(font)
    painter.setPen(QColor("#FFFFFF"))
    painter.drawText(QRectF(0.0, 0.0, float(size), float(size)), Qt.AlignmentFlag.AlignCenter, letter)
    painter.end()
    return pm


def _fetch_yt_video_description(video_url: str) -> str:
    clean = str(video_url or "").strip()
    if not clean.startswith(("http://", "https://")) or "youtu" not in clean.lower():
        return ""
    import gzip
    import html as _html

    req = urllib.request.Request(
        clean,
        headers={
            "User-Agent": HTTP_UA,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "es-419,es;q=0.9,en;q=0.8",
            "Accept-Encoding": "gzip",
            "Cookie": "CONSENT=YES+cb.20230531-04-p0.es+FX+908",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=7, context=get_ssl_context()) as resp:
            raw = resp.read(3_500_000)
            enc = str(resp.headers.get("Content-Encoding") or "").lower()
    except Exception:
        return ""
    if "gzip" in enc:
        try:
            raw = gzip.decompress(raw)
        except Exception:
            pass
    page = raw.decode("utf-8", errors="replace")
    m_short = re.search(r'"shortDescription"\s*:\s*"((?:\\.|[^"\\])*)"', page)
    if m_short:
        try:
            return json.loads('"' + m_short.group(1) + '"').strip()
        except Exception:
            pass
    m_og = re.search(r'<meta[^>]+property="og:description"[^>]+content="([^"]*)"', page)
    if m_og:
        return _html.unescape(m_og.group(1)).strip()
    return ""


class PlayerChannelMetaThread(QThread):
    """Obtiene perfil real del canal (avatar, suscriptores) y descripción del video en segundo plano."""
    meta_ready = pyqtSignal(int, dict, str)

    def __init__(self, req_id: int, channel_url: str, video_url: str, need_desc: bool = True, parent=None):
        super().__init__(parent)
        self.req_id = req_id
        self.channel_url = str(channel_url or "").strip()
        self.video_url = str(video_url or "").strip()
        self.need_desc = bool(need_desc)

    def run(self):
        if self.isInterruptionRequested():
            return
        profile: dict = {}
        description = ""
        if self.channel_url and "youtube.com" in self.channel_url.lower():
            try:
                prof = get_channel_profile(self.channel_url)
                if isinstance(prof, dict):
                    profile = prof
            except Exception:
                profile = {}
        if self.isInterruptionRequested():
            return
        if self.need_desc and self.video_url and "youtu" in self.video_url.lower():
            try:
                description = _fetch_yt_video_description(self.video_url)
            except Exception:
                description = ""
        if not description and profile.get("description"):
            description = str(profile.get("description") or "").strip()
        if not self.isInterruptionRequested():
            self.meta_ready.emit(self.req_id, profile, description)


class VideoCommentsThread(QThread):
    """Obtiene los comentarios principales de un video de YouTube en segundo plano sin bloquear la reproducción."""
    comments_ready = pyqtSignal(int, bool, list, str)

    def __init__(self, req_id: int, video_url: str, limit: int = 25, parent=None):
        super().__init__(parent)
        self.req_id = req_id
        self.video_url = str(video_url or "").strip()
        self.limit = max(5, min(60, int(limit or 25)))

    def run(self):
        if self.isInterruptionRequested():
            return
        if not self.video_url.startswith(("http://", "https://")) or "youtu" not in self.video_url.lower():
            self.comments_ready.emit(self.req_id, True, [], "Comentarios disponibles solo para videos de YouTube.")
            return
        bot_cached = _get_cached_bot_error(self.video_url)
        if bot_cached:
            self.comments_ready.emit(
                self.req_id,
                False,
                [],
                "Comentarios omitidos: YouTube solicitó verificación anti-bot.",
            )
            return
        if not ensure_ytdlp_installed():
            self.comments_ready.emit(self.req_id, False, [], "No se pudo cargar yt-dlp para obtener comentarios.")
            return
        import yt_dlp

        ydl_opts: dict = {
            "quiet": True,
            "no_warnings": True,
            "nocolor": True,
            "skip_download": True,
            "getcomments": True,
            "noplaylist": True,
            "socket_timeout": 12,
            "logger": _YtDlpSilentLogger(),
            "extractor_args": {
                "youtube": {
                    "skip": ["hls", "dash", "translated_subs"],
                    "max_comments": [str(self.limit), str(self.limit), "0", "0"],
                    "comment_sort": ["top"],
                }
            },
        }
        try:
            info = extract_ytdlp_info_resilient(
                self.video_url,
                ydl_opts,
                download=False,
                is_cancelled_fn=self.isInterruptionRequested,
                allow_auto_update=False,
            )
        except Exception as exc:
            if not self.isInterruptionRequested():
                if is_ytdlp_bot_error(exc) or "verificación anti-bot" in str(exc).lower():
                    _set_cached_bot_error(self.video_url, _build_bot_error_message())
                    self.comments_ready.emit(
                        self.req_id,
                        False,
                        [],
                        "Comentarios bloqueados: YouTube solicitó verificación anti-bot.",
                    )
                else:
                    self.comments_ready.emit(
                        self.req_id,
                        False,
                        [],
                        f"No se pudieron cargar comentarios ({str(exc)[:80]}).",
                    )
            return
        if self.isInterruptionRequested():
            return
        raw_comments = (info or {}).get("comments") or []
        parsed: list[dict] = []
        for c in raw_comments:
            if self.isInterruptionRequested():
                return
            if not isinstance(c, dict):
                continue
            text = str(c.get("text") or "").strip()
            if not text:
                continue
            try:
                likes = int(c.get("like_count") or 0)
            except (TypeError, ValueError):
                likes = 0
            parsed.append(
                {
                    "author": str(c.get("author") or "Usuario").strip(),
                    "author_thumbnail": str(c.get("author_thumbnail") or "").strip(),
                    "text": text,
                    "like_count": likes,
                    "time_text": str(c.get("_time_text") or "").strip(),
                    "is_pinned": bool(c.get("is_pinned")),
                    "author_is_uploader": bool(c.get("author_is_uploader")),
                }
            )
            if len(parsed) >= self.limit:
                break
        if not self.isInterruptionRequested():
            self.comments_ready.emit(self.req_id, True, parsed, "")


_RICH_LINK_RE = re.compile(
    r"(?P<url>(?:https?://|www\.)[^\s<>\"']+)"
    r"|(?P<ts>(?<![:\d])\b(?:\d{1,2}:)?[0-5]?\d:[0-5]\d\b(?![:\d]))",
    re.IGNORECASE,
)


def _unwrap_redirect_url(raw_url: str) -> str:
    clean = str(raw_url or "").strip()
    if not clean:
        return ""
    if not clean.lower().startswith(("http://", "https://")):
        clean = f"https://{clean}"
    try:
        parsed = urllib.parse.urlparse(clean)
        if "youtube.com" in parsed.netloc.lower() and parsed.path.lower().rstrip("/") == "/redirect":
            qs = urllib.parse.parse_qs(parsed.query)
            target = (qs.get("q") or [""])[0].strip()
            if target.startswith(("http://", "https://")):
                return target
    except Exception:
        pass
    return clean


def _linkify_rich_text(text: str, link_color: str, enable_timestamps: bool = True) -> str:
    import html as _html

    raw = str(text or "")
    if not raw:
        return ""
    parts: list[str] = []
    pos = 0
    for m in _RICH_LINK_RE.finditer(raw):
        start, end = m.span()
        if start > pos:
            parts.append(_html.escape(raw[pos:start]).replace("\n", "<br>"))

        url_tok = m.group("url")
        ts_tok = m.group("ts")
        if url_tok:
            clean_url = url_tok
            trail = ""
            while clean_url and clean_url[-1] in ".,!?;:'\">]}":
                trail = clean_url[-1] + trail
                clean_url = clean_url[:-1]
            while clean_url.endswith(")") and clean_url.count(")") > clean_url.count("("):
                trail = ")" + trail
                clean_url = clean_url[:-1]

            if clean_url:
                href = _unwrap_redirect_url(clean_url)
                shown = clean_url if len(clean_url) <= 64 else clean_url[:61] + "…"
                parts.append(
                    f'<a href="{_html.escape(href, quote=True)}" '
                    f'style="color: {link_color}; text-decoration: none; font-weight: 600;">'
                    f'{_html.escape(shown)}</a>'
                )
            if trail:
                parts.append(_html.escape(trail).replace("\n", "<br>"))
        elif ts_tok and enable_timestamps:
            segs = ts_tok.split(":")
            try:
                nums = [int(s) for s in segs]
                sec = (nums[0] * 3600 + nums[1] * 60 + nums[2]) if len(nums) == 3 else (nums[0] * 60 + nums[1])
                parts.append(
                    f'<a href="niki-seek://{sec}" '
                    f'style="color: {link_color}; text-decoration: none; font-weight: 700;">'
                    f'{_html.escape(ts_tok)}</a>'
                )
            except ValueError:
                parts.append(_html.escape(ts_tok))
        else:
            parts.append(_html.escape(m.group(0)).replace("\n", "<br>"))

        pos = end

    if pos < len(raw):
        parts.append(_html.escape(raw[pos:]).replace("\n", "<br>"))
    return "".join(parts)


class CommentCard(QFrame):
    """Fila de comentario estilo YouTube."""
    link_activated = pyqtSignal(str)

    def __init__(self, comment: dict, palette: dict, parent=None):
        super().__init__(parent)
        self.comment = comment
        self._palette = palette
        self._raw_text = str(comment.get("text") or "").strip()
        self.thumb_url = str(comment.get("author_thumbnail") or "").strip()
        self.setObjectName("CommentCard")

        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 6, 0, 6)
        lay.setSpacing(11)

        author = str(comment.get("author") or "Usuario")
        self.avatar_lbl = QLabel()
        self.avatar_lbl.setFixedSize(34, 34)
        self.avatar_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.avatar_lbl.setPixmap(make_initial_avatar(author, palette["primary"], 34))
        lay.addWidget(self.avatar_lbl, alignment=Qt.AlignmentFlag.AlignTop)

        col = QVBoxLayout()
        col.setSpacing(3)

        head = QHBoxLayout()
        head.setSpacing(6)
        self.author_lbl = QLabel(author)
        head.addWidget(self.author_lbl)

        self.badge_lbl: QLabel | None = None
        if comment.get("is_pinned"):
            self.badge_lbl = QLabel("FIJADO")
            self.badge_lbl.setObjectName("CategoryPill")
            head.addWidget(self.badge_lbl)
        elif comment.get("author_is_uploader"):
            self.badge_lbl = QLabel("AUTOR")
            self.badge_lbl.setObjectName("CategoryPill")
            head.addWidget(self.badge_lbl)

        time_txt = str(comment.get("time_text") or "").strip()
        self.time_lbl = QLabel(time_txt)
        head.addWidget(self.time_lbl)
        head.addStretch(1)
        col.addLayout(head)

        self.text_lbl = QLabel()
        self.text_lbl.setTextFormat(Qt.TextFormat.RichText)
        self.text_lbl.setOpenExternalLinks(False)
        self.text_lbl.setWordWrap(True)
        self.text_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextBrowserInteraction)
        self.text_lbl.linkActivated.connect(self.link_activated.emit)
        col.addWidget(self.text_lbl)

        likes = int(comment.get("like_count") or 0)
        self.likes_lbl = QLabel(f"♥ {likes:,}".replace(",", ".") if likes > 0 else "")
        if likes <= 0:
            self.likes_lbl.hide()
        col.addWidget(self.likes_lbl)

        lay.addLayout(col, 1)
        self.update_theme(palette)

    def set_thumbnail_pixmap(self, pm: QPixmap):
        if pm is not None and not pm.isNull():
            self.avatar_lbl.setPixmap(round_pixmap(pm, 34, 34, 17))

    def update_theme(self, palette: dict):
        self._palette = palette
        self.author_lbl.setStyleSheet(f"font-size: 12px; font-weight: 700; color: {palette['on_surface']};")
        self.time_lbl.setStyleSheet(f"font-size: 11px; color: {palette['on_surface_variant']};")
        self.text_lbl.setStyleSheet(f"font-size: 12px; color: {palette['on_surface']};")
        self.text_lbl.setText(_linkify_rich_text(self._raw_text, palette["primary"], enable_timestamps=True))
        self.likes_lbl.setStyleSheet(f"font-size: 11px; font-weight: 600; color: {palette['on_surface_variant']};")


class VideoOverlayControls(QWidget):
    """Overlay flotante estilo YouTube sobre libVLC/PyAV/QtVideo (auto-oculta tras 3s sin movimiento)."""
    back_clicked = pyqtSignal()
    play_toggle_clicked = pyqtSignal()
    fullscreen_toggle_clicked = pyqtSignal()
    quality_menu_requested = pyqtSignal()
    pip_requested = pyqtSignal()
    user_activity = pyqtSignal()

    def __init__(self, parent_window: QWidget, palette: dict, initial_volume: int = 85):
        super().__init__(
            parent_window,
            Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint,
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setMouseTracking(True)

        self._palette = palette
        self._corner_radius = 18.0
        self._controls_visible = True
        self._auto_hide = True
        self._fullscreen = False
        self._last_arrow_state: bool | None = None

        self._single_click_timer = QTimer(self)
        self._single_click_timer.setSingleShot(True)
        self._single_click_timer.setInterval(210)
        self._single_click_timer.timeout.connect(self.play_toggle_clicked.emit)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self._last_back_sz = -1
        top_bar = QWidget(self)
        top_bar.setMouseTracking(True)
        top_lay = QHBoxLayout(top_bar)
        top_lay.setContentsMargins(14, 14, 14, 0)
        top_lay.setSpacing(0)
        self.back_btn = self._make_overlay_btn("Volver", size=40)
        self.back_btn.clicked.connect(self.back_clicked.emit)
        top_lay.addWidget(self.back_btn, 0, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        top_lay.addStretch(1)
        self.top_bar_widget = top_bar
        root.addWidget(top_bar)

        root.addStretch(1)

        self.bar_widget = QWidget(self)
        self.bar_widget.setMouseTracking(True)
        bar_lay = QVBoxLayout(self.bar_widget)
        bar_lay.setContentsMargins(16, 18, 16, 12)
        bar_lay.setSpacing(6)
        self._bar_lay = bar_lay

        self.seek_slider = ClickJumpSlider(Qt.Orientation.Horizontal, self.bar_widget, edge_pad=8.0)
        self.seek_slider.setRange(0, 0)
        self.seek_slider.setFixedHeight(20)
        bar_lay.addWidget(self.seek_slider)

        row = QHBoxLayout()
        row.setContentsMargins(2, 0, 2, 0)
        row.setSpacing(6)
        self._ctrl_row = row

        self.prev_btn = self._make_overlay_btn("Anterior")
        self.play_btn = self._make_overlay_btn("Reproducir / Pausar", size=40)
        self.next_btn = self._make_overlay_btn("Siguiente")
        self.mute_btn = self._make_overlay_btn("Silenciar")

        self.vol_slider = ClickJumpSlider(Qt.Orientation.Horizontal, self.bar_widget, edge_pad=6.0)
        self.vol_slider.setRange(0, 100)
        self.vol_slider.setValue(int(initial_volume))
        self.vol_slider.setFixedWidth(84)

        self.time_cur_lbl = QLabel("0:00")
        self.time_sep_lbl = QLabel("/")
        self.time_tot_lbl = QLabel("0:00")

        self.shuffle_btn = self._make_overlay_btn("Aleatorio")
        self.repeat_btn = self._make_overlay_btn("Repetir")
        self.quality_btn = self._make_overlay_btn("Calidad de video")
        self.quality_btn.clicked.connect(self.quality_menu_requested.emit)
        self.pip_btn = self._make_overlay_btn("Mini-reproductor flotante (PiP)")
        self.pip_btn.clicked.connect(self.pip_requested.emit)
        self.fs_btn = self._make_overlay_btn("Pantalla completa (F11)")

        row.addWidget(self.prev_btn)
        row.addWidget(self.play_btn)
        row.addWidget(self.next_btn)
        row.addSpacing(4)
        row.addWidget(self.mute_btn)
        row.addWidget(self.vol_slider)
        row.addSpacing(8)
        row.addWidget(self.time_cur_lbl)
        row.addWidget(self.time_sep_lbl)
        row.addWidget(self.time_tot_lbl)
        row.addStretch(1)
        row.addWidget(self.shuffle_btn)
        row.addWidget(self.repeat_btn)
        row.addWidget(self.quality_btn)
        row.addWidget(self.pip_btn)
        row.addWidget(self.fs_btn)
        bar_lay.addLayout(row)

        root.addWidget(self.bar_widget)
        self.update_theme(palette)

    def _make_overlay_btn(self, tooltip: str, size: int = 34) -> QToolButton:
        btn = QToolButton(self)
        btn.setToolTip(tooltip)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setFixedSize(size, size)
        btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        return btn

    def set_corner_radius(self, radius: float):
        if abs(self._corner_radius - float(radius)) > 0.1:
            self._corner_radius = float(radius)
            self.update()

    def set_auto_hide_mode(self, enabled: bool):
        flag = bool(enabled)
        if flag == self._auto_hide:
            return
        self._auto_hide = flag
        if not self._auto_hide:
            self.set_controls_visible(True)

    def set_fullscreen_mode(self, enabled: bool):
        flag = bool(enabled)
        if flag == self._fullscreen and self.top_bar_widget.isVisible() == (not flag):
            return
        self._fullscreen = flag
        self.top_bar_widget.setVisible(not self._fullscreen)
        self.back_btn.setVisible(self._controls_visible and not self._fullscreen)

    def _refresh_cursor_shape(self, show_arrow: bool):
        flag = bool(show_arrow)
        if self._last_arrow_state is flag:
            return
        self._last_arrow_state = flag
        self.setCursor(Qt.CursorShape.ArrowCursor if flag else Qt.CursorShape.BlankCursor)

    def set_controls_visible(self, visible: bool):
        target = bool(visible) if self._auto_hide else True
        changed = (target != self._controls_visible)
        if not changed and self.bar_widget.isVisible() == target:
            show_arrow = target or (not self._fullscreen)
            self._refresh_cursor_shape(show_arrow)
            return
        self._controls_visible = target
        self.bar_widget.setVisible(target)
        self.top_bar_widget.setVisible(not self._fullscreen)
        self.back_btn.setVisible(target and not self._fullscreen)
        show_arrow = target or (not self._fullscreen)
        self._refresh_cursor_shape(show_arrow)
        if changed:
            self.update()

    def set_quality_badge(self, text: str):
        clean = (text or "").strip().upper()
        if not clean:
            self.quality_btn.setToolTip("Calidad de video")
            return
        self.quality_btn.setToolTip(f"Calidad · {clean}")

    def controls_are_visible(self) -> bool:
        return self._controls_visible

    def adapt_to_canvas(self, canvas_w: int, canvas_h: int):
        w = max(200, int(canvas_w))
        h = max(120, int(canvas_h))
        ckey = (w, h)
        if getattr(self, "_last_canvas_key", None) == ckey:
            return
        self._last_canvas_key = ckey
        compact = w < 520 or h < 300
        ultra = w < 380
        scale = max(0.75, min(1.35, min(w / 960.0, h / 540.0)))
        btn_sz = max(26, min(46, int(round(34 * scale))))
        play_sz = max(30, min(54, int(round(40 * scale))))
        back_sz = max(34, min(44, int(round(40 * scale))))
        if back_sz != self._last_back_sz:
            self._last_back_sz = back_sz
            self.back_btn.setFixedSize(back_sz, back_sz)
            br = back_sz // 2
            self.back_btn.setStyleSheet(
                f"QToolButton {{ background-color: rgba(18, 20, 26, 178); "
                f"border: 1px solid rgba(255, 255, 255, 42); border-radius: {br}px; }}"
                f"QToolButton:hover {{ background-color: rgba(34, 38, 48, 224); "
                f"border: 1px solid rgba(255, 255, 255, 86); }}"
                f"QToolButton:pressed {{ background-color: rgba(52, 58, 72, 236); }}"
            )
        for b in (self.prev_btn, self.next_btn, self.mute_btn, self.shuffle_btn, self.repeat_btn, self.quality_btn, self.pip_btn, self.fs_btn):
            b.setFixedSize(btn_sz, btn_sz)
        self.play_btn.setFixedSize(play_sz, play_sz)
        self.seek_slider.setFixedHeight(max(16, min(28, int(round(22 * scale)))))
        vol_w = 0 if ultra else max(48, min(110, int(round(84 * scale))))
        self.vol_slider.setVisible(not ultra)
        if not ultra:
            self.vol_slider.setFixedWidth(vol_w)
        self.time_sep_lbl.setVisible(not ultra)
        self.time_tot_lbl.setVisible(not ultra)
        self.shuffle_btn.setVisible(not compact)
        self.repeat_btn.setVisible(not compact)
        mx = 8 if compact else max(12, min(26, int(round(16 * scale))))
        mt = 8 if compact else max(12, min(24, int(round(18 * scale))))
        mb = 6 if compact else max(8, min(18, int(round(12 * scale))))
        self._bar_lay.setContentsMargins(mx, mt, mx, mb)
        self._bar_lay.setSpacing(3 if compact else max(4, min(10, int(round(6 * scale)))))
        self._ctrl_row.setSpacing(2 if compact else max(4, min(10, int(round(6 * scale)))))

    def is_cursor_inside_bar(self) -> bool:
        if not self.isVisible() or not self._controls_visible:
            return False
        cur = QCursor.pos()
        local = self.bar_widget.mapFromGlobal(cur)
        if self.bar_widget.rect().adjusted(-6, -10, 6, 6).contains(local):
            return True
        if self.back_btn.isVisible():
            b_local = self.back_btn.mapFromGlobal(cur)
            if self.back_btn.rect().adjusted(-6, -6, 6, 6).contains(b_local):
                return True
        return False

    def update_theme(self, palette: dict):
        self._palette = palette
        primary = palette["primary"]
        primary_hover = palette["primary_hover"]
        btn_css = (
            "QToolButton { background: transparent; border: none; border-radius: 17px; }"
            "QToolButton:hover { background-color: rgba(255, 255, 255, 42); }"
            "QToolButton:pressed { background-color: rgba(255, 255, 255, 70); }"
        )
        for b in (self.prev_btn, self.play_btn, self.next_btn, self.mute_btn, self.shuffle_btn, self.repeat_btn, self.quality_btn, self.pip_btn, self.fs_btn):
            b.setStyleSheet(btn_css)
        r = max(17, self.back_btn.height() // 2)
        self.back_btn.setIcon(make_icon("arrow_back", "#FFFFFF", 19))
        self.back_btn.setStyleSheet(
            f"QToolButton {{ background-color: rgba(18, 20, 26, 178); "
            f"border: 1px solid rgba(255, 255, 255, 42); border-radius: {r}px; }}"
            f"QToolButton:hover {{ background-color: rgba(34, 38, 48, 224); "
            f"border: 1px solid rgba(255, 255, 255, 86); }}"
            f"QToolButton:pressed {{ background-color: rgba(52, 58, 72, 236); }}"
        )
        self.quality_btn.setIcon(make_icon("settings", "#FFFFFF", 19))
        self.pip_btn.setIcon(make_icon("pip", "#FFFFFF", 18))
        self.play_btn.setStyleSheet(
            "QToolButton { background-color: rgba(255, 255, 255, 36); border: none; border-radius: 20px; }"
            "QToolButton:hover { background-color: rgba(255, 255, 255, 68); }"
            "QToolButton:pressed { background-color: rgba(255, 255, 255, 92); }"
        )
        lbl_css = "color: #FFFFFF; font-size: 12px; font-weight: 600; background: transparent;"
        self.time_cur_lbl.setStyleSheet(lbl_css)
        self.time_tot_lbl.setStyleSheet("color: rgba(255, 255, 255, 195); font-size: 12px; font-weight: 500; background: transparent;")
        self.time_sep_lbl.setStyleSheet("color: rgba(255, 255, 255, 145); font-size: 11px; background: transparent;")

        self.seek_slider.setFixedHeight(24)
        self.seek_slider.set_sleek_theme(
            fill_hex=primary,
            hover_hex=primary_hover,
            track_rgba=(255, 255, 255, 86),
            thumb_hex=primary,
            ring_hex="#FFFFFF",
            track_h=4.0,
            thumb_r=6.0,
            edge_pad=10.0,
        )
        self.vol_slider.setFixedHeight(22)
        self.vol_slider.set_sleek_theme(
            fill_hex="#FFFFFF",
            hover_hex="#FFFFFF",
            track_rgba=(255, 255, 255, 82),
            thumb_hex="#FFFFFF",
            ring_hex=None,
            track_h=3.5,
            thumb_r=5.0,
            edge_pad=8.0,
        )
        self.update()

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = QRectF(self.rect())
        w, h = rect.width(), rect.height()
        if w < 2 or h < 2:
            painter.end()
            return

        if self._corner_radius > 0.0:
            clip = QPainterPath()
            clip.addRoundedRect(rect, self._corner_radius, self._corner_radius)
            painter.setClipPath(clip)

        if not self._fullscreen:
            # En modo ventana mantiene una capa mínima para capturar clic/doble-clic sobre libVLC
            painter.fillRect(rect, QColor(0, 0, 0, 1))

        if self._controls_visible:
            scrim_h = h if self._fullscreen else min(h, 130.0)
            grad = QLinearGradient(0.0, h - scrim_h, 0.0, h)
            grad.setColorAt(0.0, QColor(0, 0, 0, 0))
            grad.setColorAt(0.55, QColor(0, 0, 0, 155))
            grad.setColorAt(1.0, QColor(0, 0, 0, 228))
            painter.fillRect(QRectF(0.0, h - scrim_h, w, scrim_h), grad)

        painter.end()

    def enterEvent(self, event):
        self._refresh_cursor_shape(True)
        self.user_activity.emit()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._refresh_cursor_shape(True)
        super().leaveEvent(event)

    def mouseMoveEvent(self, event):
        if not self._controls_visible or self.cursor().shape() != Qt.CursorShape.ArrowCursor:
            self._refresh_cursor_shape(True)
        self.user_activity.emit()
        super().mouseMoveEvent(event)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            if not self.is_cursor_inside_bar():
                self._single_click_timer.start()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and not self.is_cursor_inside_bar():
            self._single_click_timer.stop()
            self.fullscreen_toggle_clicked.emit()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)


class DepsInstallThread(QThread):
    """Installs one or all Niki dependencies into %APPDATA%\\niki\\bin\\ with live progress."""
    progress = pyqtSignal(str, int, str)
    item_finished = pyqtSignal(str, bool, str)
    all_finished = pyqtSignal(dict)

    def __init__(self, target_key: str = "__all__", force: bool = False, parent=None):
        super().__init__(parent)
        self.target_key = target_key
        self.force = bool(force)

    def run(self):
        def _cb(key: str, pct: int, msg: str):
            self.progress.emit(key, int(pct), str(msg))

        if self.target_key == "__all__":
            results = {}
            for spec in DEPENDENCY_SPECS:
                if self.isInterruptionRequested():
                    break
                ok, msg = install_dependency(spec.key, progress_cb=_cb, force=self.force)
                results[spec.key] = (ok, msg)
                self.item_finished.emit(spec.key, ok, msg)
            self.all_finished.emit(results)
        else:
            ok, msg = install_dependency(self.target_key, progress_cb=_cb, force=self.force)
            self.item_finished.emit(self.target_key, ok, msg)
            self.all_finished.emit({self.target_key: (ok, msg)})


class DependencyCard(QFrame):
    """Card displaying a dependency's persistent status, path, progress, and action button."""
    action_requested = pyqtSignal(str, bool)  # (key, force_reinstall)

    def __init__(self, status: dict, palette: dict, parent=None):
        super().__init__(parent)
        self.dep_key = str(status["key"])
        self._status = status
        self._palette = palette
        self._busy = False
        self.setObjectName("DownloadCard")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)

        lay = QHBoxLayout(self)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.setSpacing(14)

        self.badge = QLabel()
        self.badge.setFixedSize(46, 46)
        self.badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(self.badge, alignment=Qt.AlignmentFlag.AlignTop)

        col = QVBoxLayout()
        col.setSpacing(5)

        top = QHBoxLayout()
        top.setSpacing(8)
        self.title_lbl = QLabel(status["title"])
        self.title_lbl.setWordWrap(True)
        top.addWidget(self.title_lbl)

        self.state_pill = QLabel("")
        top.addWidget(self.state_pill)
        top.addStretch(1)
        col.addLayout(top)

        self.sub_lbl = QLabel(status["subtitle"])
        self.sub_lbl.setWordWrap(True)
        col.addWidget(self.sub_lbl)

        self.meta_lbl = QLabel("")
        self.meta_lbl.setWordWrap(True)
        col.addWidget(self.meta_lbl)

        self.progress_bar = QProgressBar()
        self.progress_bar.setObjectName("DownloadProgress")
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setTextVisible(False)
        self.progress_bar.hide()
        col.addWidget(self.progress_bar)

        self.live_lbl = QLabel("")
        self.live_lbl.setWordWrap(True)
        self.live_lbl.hide()
        col.addWidget(self.live_lbl)

        lay.addLayout(col, 1)

        self.action_btn = QPushButton("Instalar")
        self.action_btn.setProperty("class", "FilledBtn")
        self.action_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.action_btn.clicked.connect(self._on_action_clicked)
        lay.addWidget(self.action_btn, alignment=Qt.AlignmentFlag.AlignVCenter)

        self.apply_status(status)

    def _on_action_clicked(self):
        if self._busy:
            return
        force = bool(self._status.get("installed") and self._status.get("in_niki_dir"))
        self.action_requested.emit(self.dep_key, force)

    def set_busy(self, busy: bool):
        self._busy = bool(busy)
        self.action_btn.setEnabled(not self._busy)
        if self._busy:
            self.progress_bar.show()
            self.live_lbl.show()

    def set_progress(self, pct: int, message: str):
        self.progress_bar.show()
        self.progress_bar.setValue(max(0, min(100, int(pct))))
        self.live_lbl.setText(message)
        self.live_lbl.show()

    def apply_status(self, status: dict):
        self._status = status
        installed = bool(status.get("installed"))
        in_bin = bool(status.get("in_niki_dir"))
        p = self._palette

        if installed and in_bin:
            badge_bg = "#0B7A4B"
            pill_txt = "LISTO EN NIKI"
            btn_txt = "Reparar"
            btn_cls = "OutlineBtn"
        elif installed:
            badge_bg = "#1A73E8"
            pill_txt = "LISTO (SISTEMA)"
            btn_txt = "Copiar a Niki"
            btn_cls = "TonalBtn"
        else:
            badge_bg = "#B3261E"
            pill_txt = "FALTA INSTALAR"
            btn_txt = "Instalar"
            btn_cls = "FilledBtn"

        self.badge.setPixmap(make_badge_pixmap(status.get("icon", "download"), status.get("accent", p["primary"]), "#FFFFFF", 46, 14))
        self.state_pill.setText(pill_txt)
        self.state_pill.setStyleSheet(
            f"background-color: {badge_bg}; color: #FFFFFF; border-radius: 9px; "
            "padding: 2px 8px; font-size: 9px; font-weight: 800;"
        )
        self.title_lbl.setStyleSheet(f"font-size: 14px; font-weight: 700; color: {p['on_surface']};")
        self.sub_lbl.setStyleSheet(f"font-size: 11px; color: {p['on_surface_variant']};")

        parts: list[str] = []
        if status.get("version"):
            parts.append(f"Versión: {status['version']}")
        sz = int(status.get("size_bytes") or 0)
        if sz > 0:
            parts.append(f"Tamaño: {_format_size_mb(sz)}")
        if status.get("path"):
            parts.append(f"Ruta: {status['path']}")
        if status.get("verified_at"):
            parts.append(f"Recordado: {status['verified_at']}")
        if not installed and status.get("last_error"):
            parts.append(f"Último error: {status['last_error']}")
        self.meta_lbl.setText("  ·  ".join(parts) if parts else "Aún no verificado en disco.")
        self.meta_lbl.setStyleSheet(f"font-size: 11px; font-weight: 500; color: {p['on_surface_variant']};")

        self.action_btn.setText(btn_txt)
        self.action_btn.setProperty("class", btn_cls)
        self.action_btn.style().unpolish(self.action_btn)
        self.action_btn.style().polish(self.action_btn)
        self.live_lbl.setStyleSheet(f"font-size: 11px; color: {p['primary']}; font-weight: 600;")

    def update_theme(self, palette: dict):
        self._palette = palette
        self.apply_status(self._status)


PLATFORM_DISCOVER_QUERIES: dict[str, list[str]] = {
    "youtube": [
        "musica popular 2026",
        "tendencias español",
        "podcast tecnologia español",
        "documentales 4k español",
        "top music hits",
    ],
    "yt_music": [
        "top hits 2026",
        "exitos en español",
        "pop latino hits",
        "rock en español",
        "lofi hip hop",
    ],
    "deezer": [
        "top hits",
        "pop latino",
        "rock clasico",
        "electronica chill",
        "indie español",
    ],
    "soundcloud": [
        "lofi beats",
        "electronic remix",
        "chill mix",
        "synthwave",
        "hip hop instrumental",
    ],
    "itunes": [
        "top hits",
        "latin hits",
        "classic rock",
        "indie pop",
        "soundtrack",
    ],
    "dailymotion": [
        "noticias",
        "musica",
        "tecnologia",
        "deportes",
        "documental",
    ],
    "radio": [
        "pop",
        "rock",
        "latin",
        "jazz",
        "news",
    ],
    "audius": [
        "electronic",
        "lofi",
        "chill",
        "hip hop",
        "house",
    ],
    "mixcloud": [
        "deep house",
        "chillout mix",
        "lofi mix",
        "disco funk",
        "techno",
    ],
    "archive": [
        "classic concert",
        "jazz",
        "documentary",
        "retro music",
        "live performance",
    ],
    "peertube": [
        "music",
        "science",
        "nature",
        "linux",
        "blender",
    ],
    "podcasts": [
        "tecnologia",
        "historia",
        "ciencia",
        "noticias",
        "psicologia",
    ],
    "tiktok": [
        "tendencias",
    ],
}


class _FullscreenFadeCurtain(QWidget):
    """Cortina negra frameless para fundido fade-out/fade-in compatible con HWND de libVLC."""

    def __init__(self, parent=None):
        super().__init__(
            parent,
            Qt.WindowType.Tool
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint,
        )
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        pal = self.palette()
        pal.setColor(QPalette.ColorRole.Window, QColor("#000000"))
        self.setAutoFillBackground(True)
        self.setPalette(pal)
        self._anim = QPropertyAnimation(self, b"windowOpacity", self)
        self.setWindowOpacity(0.0)

    def stop_fade(self):
        try:
            self._anim.finished.disconnect()
        except Exception:
            pass
        if self._anim.state() == QPropertyAnimation.State.Running:
            self._anim.stop()

    def fade_to(self, target_opacity: float, duration_ms: int, easing: QEasingCurve.Type, on_done=None):
        self.stop_fade()
        start_op = max(0.0, min(1.0, float(self.windowOpacity())))
        end_op = max(0.0, min(1.0, float(target_opacity)))
        if on_done is not None:
            self._anim.finished.connect(on_done)
        self._anim.setDuration(max(40, int(duration_ms)))
        self._anim.setStartValue(start_op)
        self._anim.setEndValue(end_op)
        self._anim.setEasingCurve(easing)
        self._anim.start()


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.config = ConfigManager()
        self.library = LibraryStore()
        self.palette = get_palette(self.config.data["theme"], self.config.data["accent"])
        self.music_downloads_dir = get_music_downloads_dir()
        self.video_downloads_dir = get_video_downloads_dir()
        self.downloads_dir = self.video_downloads_dir
        self.downloads_index = DownloadsIndex()
        self._downloads_filter = "all"  # "all" | "music" | "video"
        self._active_toasts: list[MacDownloadNotification] = []
        self._floating_dl_cards: list[FloatingDownloadCard] = []
        self._worker_dl_cards: dict[MediaDownloadThread, FloatingDownloadCard] = {}
        self.thumb_cache = ThumbnailCache(self)
        self.thumb_cache.thumb_ready.connect(self._on_thumbnail_ready)
        sync_memory_on_startup()
        self._ffmpeg_dir = find_ffmpeg_dir()
        self._deps_worker: DepsInstallThread | None = None
        self._dep_cards: dict[str, DependencyCard] = {}

        self.active_section = "home"
        self._session_rng = random.SystemRandom()
        self._session_seed = self._session_rng.randint(1, 999999)
        self._home_profiles_cache: dict[str, dict] = _load_home_profiles_cache()
        self._home_profiles_worker: HomeArtistProfilesThread | None = None
        self._pending_home_profile_workers: list[HomeArtistProfilesThread] = []
        self._home_top_artists: list[dict] = []
        self.home_source_cards: list[HomeSourceCard] = []
        self.home_mood_cards: list[HomeGenrePill] = []
        self.home_mini_cards: list[HomeMiniMediaCard] = []
        self.home_stat_cards: list[HomeStatCard] = []
        self.home_creator_tiles: list[HomeCreatorTile] = []
        self.home_sub_tiles: list[HomeSubscriptionPill] = []
        self.home_badge_cards: list[HomeFanBadgeCard] = []
        self.home_milestone_pills: list[HomeMilestonePill] = []
        self.home_dna_card: HomeDnaCard | None = None
        self.home_history_rows: list[HomeHistoryRow] = []
        self._home_mix_cards: list[HomeMixCard] = []
        self._home_clock_timer = QTimer(self)
        self._home_clock_timer.setInterval(60000)
        self._home_clock_timer.timeout.connect(self._on_home_clock_tick)

        self.current_payload: dict | None = None
        self.current_items: list[dict] = []
        self.current_cards: list[MediaCard] = []
        self.download_cards: list[DownloadCard] = []
        self.queue_cards: list[QueueCard] = []
        self.rail_buttons: dict[str, NavRailButton] = {}
        self.search_worker: SearchThread | None = None
        self.channel_worker: ChannelVideosThread | None = None
        self.related_worker: RelatedVideosThread | None = None
        self.resolve_worker: ResolveStreamThread | None = None
        self._pending_search_workers: list[SearchThread] = []
        self._pending_channel_workers: list[ChannelVideosThread] = []
        self._pending_related_workers: list[RelatedVideosThread] = []
        self._pending_resolve_workers: list[ResolveStreamThread] = []
        self.download_workers: list[MediaDownloadThread] = []
        self._search_request_id = 0
        self._play_request_id = 0
        self._related_request_id = 0
        self._last_grid_cols = 0
        self._has_more = False
        self._next_offset = 0
        self._current_query = ""
        self._is_discover_feed = False
        self._loaded_feed_source_id = ""
        self._discover_cache: dict[str, dict] = {}
        self._matched_channel: dict | None = None
        self._channel_mode_url = ""
        self._channel_mode_name = ""
        self._channel_hero_profile: dict = {}
        self._channel_hero_worker: ChannelHeroFetchThread | None = None
        self._pending_channel_hero_workers: list[ChannelHeroFetchThread] = []
        self._banner_hd_worker: BannerHiResThread | None = None
        self._pending_banner_workers: list[BannerHiResThread] = []
        self._pip_dismissed = False
        self._video_in_pip = False
        self._is_loading_more = False
        self.related_items: list[dict] = []
        self.right_panel_mode = "queue"
        self.autoplay_enabled = bool(self.config.data.get("autoplay_enabled", True))
        self._automix_worker: AutoMixRadioThread | None = None
        self._pending_automix_workers: list[AutoMixRadioThread] = []
        self._automix_request_id = 0
        self._automix_in_flight = False
        self._autoplay_consecutive_errors = 0
        self._session_played_keys: list[str] = []
        self._session_played_sigs: set[str] = set()
        self._current_mix_label = ""
        saved_pip_mode = str(self.config.data.get("pip_mode") or "docked").strip().lower()
        self._pip_mode = saved_pip_mode if saved_pip_mode in ("docked", "detached") else "docked"
        self._active_quality_override = ""
        self._last_known_good_pos_ms = 0
        self._seamless_switch_in_flight = False
        self._seamless_switch_was_paused = False
        self._non_vlc_pending_resume_ms = 0
        self._non_vlc_resume_attempts = 0
        self._pip_quality_timer = QTimer(self)
        self._pip_quality_timer.setSingleShot(True)
        self._pip_quality_timer.setInterval(750)
        self._pip_quality_timer.timeout.connect(self._evaluate_pip_quality_policy)
        self._home_dirty = False
        self._video_in_detached_pip = False
        self._home_refresh_timer = QTimer(self)
        self._home_refresh_timer.setSingleShot(True)
        self._home_refresh_timer.setInterval(45)
        self._home_refresh_timer.timeout.connect(self._run_deferred_home_refresh)

        self._cards_render_queue: list[tuple[int, dict]] = []
        self._render_cols = 4
        self._card_batch_timer = QTimer(self)
        self._card_batch_timer.setInterval(12)
        self._card_batch_timer.timeout.connect(self._append_next_card_batch)

        # Estado del reproductor nativo integrado
        self.queue: list[dict] = []
        self.queue_index = -1
        self.current_playing_item: dict | None = None
        self.current_playing_kind = "music"
        self.shuffle_enabled = False
        self.repeat_enabled = False
        self._seeking = False
        self._seek_target_ms = 0
        self._seek_grace_until = 0.0
        self._player_fullscreen = False
        self._pre_fs_was_maximized = False
        self._pre_fs_was_fullscreen = False
        self._fs_transitioning = False
        self._player_cursor_hidden = False
        self._fs_settle_timer = QTimer(self)
        self._fs_settle_timer.setSingleShot(True)
        self._fs_settle_timer.timeout.connect(self._on_fs_settle_done)
        self._fs_single_click_timer = QTimer(self)
        self._fs_single_click_timer.setSingleShot(True)
        self._fs_single_click_timer.setInterval(210)
        self._fs_single_click_timer.timeout.connect(self.toggle_play_pause)
        self._player_meta_req_id = 0
        self._player_meta_worker: PlayerChannelMetaThread | None = None
        self._pending_meta_workers: list[PlayerChannelMetaThread] = []
        self._qualities_req_id = 0
        self._qualities_worker: StreamQualitiesThread | None = None
        self._pending_qualities_workers: list[StreamQualitiesThread] = []
        self._available_qualities: list[dict] = []
        self._current_quality_label = ""
        self._quality_menu_open = False
        self._stream_fallback_used = False
        self._comments_req_id = 0
        self._comments_worker: VideoCommentsThread | None = None
        self._pending_comments_workers: list[VideoCommentsThread] = []
        self._video_comments_cache: dict[str, list[dict]] = {}
        self._comment_cards: list[CommentCard] = []
        self._comments_delay_timer = QTimer(self)
        self._comments_delay_timer.setSingleShot(True)
        self._comments_delay_timer.setInterval(5000)
        self._comments_delay_timer.timeout.connect(self._on_comments_delay_fire)
        self._pending_comments_item: dict | None = None
        self._deferred_meta_timer = QTimer(self)
        self._deferred_meta_timer.setSingleShot(True)
        self._deferred_meta_timer.setInterval(950)
        self._deferred_meta_timer.timeout.connect(self._on_deferred_meta_fire)
        self._pending_meta_item: dict | None = None
        self._pending_meta_need_desc = True
        self._current_channel_profile: dict = {}
        self._current_channel_avatar_url = ""
        self._current_full_description = ""
        self._desc_expanded = False
        self._video_desc_cache: dict[str, str] = {}
        self._thumb_waiters: dict[str, list[object]] = {}
        self._lazy_thumb_timer = QTimer(self)
        self._lazy_thumb_timer.setSingleShot(True)
        self._lazy_thumb_timer.setInterval(90)
        self._lazy_thumb_timer.timeout.connect(self._load_visible_thumbs)
        self._last_overlay_cursor = QPoint(-9999, -9999)
        self._was_inside_stage = False
        self._overlay_hide_timer = QTimer(self)
        self._overlay_hide_timer.setSingleShot(True)
        self._overlay_hide_timer.setInterval(3000)
        self._overlay_hide_timer.timeout.connect(self._on_overlay_hide_timeout)
        self._overlay_poll_timer = QTimer(self)
        self._overlay_poll_timer.setInterval(260 if LOW_END_PC else 180)
        self._overlay_poll_timer.timeout.connect(self._on_overlay_poll_tick)
        self.player = None
        self.audio_output = None

        self._resize_timer = QTimer(self)
        self._resize_timer.setSingleShot(True)
        self._resize_timer.timeout.connect(self._rebuild_cards_debounced)

        self._metrics_timer = QTimer(self)
        self._metrics_timer.setSingleShot(True)
        self._metrics_timer.timeout.connect(self._apply_responsive_metrics)
        self._current_scale = 1.0
        self._last_home_stat_cols = 0
        self._last_home_source_cols = 0
        self._last_home_mood_cols = 0
        self._last_home_recent_cols = 0
        self._screen_signals_hooked = False

        self.setWindowTitle("Niki")
        avail_init = _active_available_geometry(self)
        init_w = min(1320, max(640, int(avail_init.width() * 0.90)))
        init_h = min(840, max(480, int(avail_init.height() * 0.90)))
        self.resize(init_w, init_h)
        self.setMinimumSize(640, 480)
        self.setWindowIcon(load_niki_window_icon())

        self._loading_safety_timer = QTimer(self)
        self._loading_safety_timer.setSingleShot(True)
        self._loading_safety_timer.timeout.connect(self._reveal_video_stage)

        self._build_ui()
        if MULTIMEDIA_AVAILABLE and _ACTIVE_PLAYER_ENGINE == "vlc":
            self.player = VlcMediaPlayer(self)
            self.audio_output = VlcAudioOutput(self.player)
            self.audio_output.setVolume(max(0.0, min(1.0, self.config.data.get("volume", 85) / 100.0)))
            self.player.setAudioOutput(self.audio_output)
            if isinstance(self.video_widget, VlcVideoWidget):
                self.player.setVideoOutput(self.video_widget)
            self.player.statusMessage.connect(self._on_vlc_status_msg, Qt.ConnectionType.QueuedConnection)
            self.player.bufferingChanged.connect(self._on_vlc_buffering, Qt.ConnectionType.QueuedConnection)
            self.player.videoReady.connect(self._reveal_video_stage, Qt.ConnectionType.QueuedConnection)
            self.player.videoSizeChanged.connect(self._on_vlc_video_size, Qt.ConnectionType.QueuedConnection)
            self.player.positionChanged.connect(self._on_player_position)
            self.player.durationChanged.connect(self._on_player_duration)
            self.player.playbackStateChanged.connect(self._on_player_state)
            self.player.mediaStatusChanged.connect(self._on_media_status)
            self.player.errorOccurred.connect(self._on_player_error)
        elif MULTIMEDIA_AVAILABLE and _ACTIVE_PLAYER_ENGINE == "pyav":
            self.player = AvMediaPlayer(self)
            self.audio_output = AvAudioOutput(self.player)
            self.audio_output.setVolume(max(0.0, min(1.0, self.config.data.get("volume", 85) / 100.0)))
            self.player.setAudioOutput(self.audio_output)
            if isinstance(self.video_widget, RoundedVideoView):
                self.player.frameReady.connect(self.video_widget.set_image, Qt.ConnectionType.QueuedConnection)
            self.player.frameReady.connect(lambda _img: self._reveal_video_stage(), Qt.ConnectionType.QueuedConnection)
            self.player.positionChanged.connect(self._on_player_position)
            self.player.durationChanged.connect(self._on_player_duration)
            self.player.playbackStateChanged.connect(self._on_player_state)
            self.player.mediaStatusChanged.connect(self._on_media_status)
            self.player.errorOccurred.connect(self._on_player_error)
        elif MULTIMEDIA_AVAILABLE:
            self.player = QMediaPlayer(self)
            self.audio_output = QAudioOutput(self)
            self.audio_output.setVolume(max(0.0, min(1.0, self.config.data.get("volume", 85) / 100.0)))
            self.player.setAudioOutput(self.audio_output)
            if VIDEO_WIDGET_AVAILABLE and isinstance(self.video_widget, FittedVideoContainer):
                self.player.setVideoOutput(self.video_widget.native_video)
            elif VIDEO_SINK_AVAILABLE and isinstance(self.video_widget, RoundedVideoView):
                self.player.setVideoSink(self.video_widget.video_sink)
            elif VIDEO_WIDGET_AVAILABLE and self.video_widget is not None:
                self.player.setVideoOutput(self.video_widget)
            self.player.positionChanged.connect(self._on_player_position)
            self.player.durationChanged.connect(self._on_player_duration)
            self.player.playbackStateChanged.connect(self._on_player_state)
            self.player.mediaStatusChanged.connect(self._on_media_status)
            self.player.errorOccurred.connect(self._on_player_error)

        self._build_shortcuts()
        self.apply_theme()
        self._home_clock_timer.start()
        self._show_section("home")

    def _build_ui(self):
        root = QWidget()
        self.setCentralWidget(root)
        root_layout = QHBoxLayout(root)
        root_layout.setContentsMargins(0, 0, 0, 0)
        root_layout.setSpacing(0)

        # ---- 1. NAVIGATION RAIL ----
        self.nav_rail = QWidget()
        self.nav_rail.setObjectName("NavRail")
        self.nav_rail.setFixedWidth(78)
        rail_layout = QVBoxLayout(self.nav_rail)
        rail_layout.setContentsMargins(2, 12, 2, 12)
        rail_layout.setSpacing(6)

        self.brand_badge = QLabel()
        self.brand_badge.setFixedSize(46, 46)
        self.brand_badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.brand_badge.setCursor(Qt.CursorShape.PointingHandCursor)
        self.brand_badge.setToolTip("Niki — Inicio")
        self.brand_badge.mouseReleaseEvent = (
            lambda e: self._show_section("home") if e.button() == Qt.MouseButton.LeftButton else None
        )
        rail_layout.addWidget(self.brand_badge, alignment=Qt.AlignmentFlag.AlignCenter)
        rail_layout.addSpacing(4)

        rail_scroll = QScrollArea()
        rail_scroll.setWidgetResizable(True)
        rail_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        rail_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.rail_items_container = QWidget()
        self.rail_items_container.setObjectName("RailItemsContainer")
        self.rail_items_layout = QVBoxLayout(self.rail_items_container)
        self.rail_items_layout.setContentsMargins(0, 0, 0, 0)
        self.rail_items_layout.setSpacing(4)
        self.rail_items_layout.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignHCenter)
        rail_scroll.setWidget(self.rail_items_container)
        rail_layout.addWidget(rail_scroll, 1)

        self.rail_theme_btn = self._make_icon_btn("Cambiar tema (Ctrl+D)", self.toggle_theme)
        self.rail_settings_btn = self._make_icon_btn("Ajustes", self.open_settings)
        rail_layout.addWidget(self.rail_theme_btn, alignment=Qt.AlignmentFlag.AlignCenter)
        rail_layout.addWidget(self.rail_settings_btn, alignment=Qt.AlignmentFlag.AlignCenter)
        root_layout.addWidget(self.nav_rail)

        # ---- 2. COLUMNA PRINCIPAL ----
        right_col = QWidget()
        right_layout = QVBoxLayout(right_col)
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_layout.setSpacing(0)

        # Barra superior (búsqueda global Material 3)
        self.top_bar = QWidget()
        self.top_bar.setObjectName("TopBar")
        self.top_bar.setFixedHeight(66)
        top_layout = QHBoxLayout(self.top_bar)
        top_layout.setContentsMargins(16, 8, 16, 8)
        top_layout.setSpacing(10)

        hero_box = QFrame()
        hero_box.setObjectName("HeroSearchBox")
        hero_box.setFrameShape(QFrame.Shape.NoFrame)
        hero_box.setLineWidth(0)
        hero_box.setFixedHeight(48)
        hero_layout = QHBoxLayout(hero_box)
        hero_layout.setContentsMargins(14, 6, 6, 6)
        hero_layout.setSpacing(8)

        self.search_icon_lbl = QLabel()
        hero_layout.addWidget(self.search_icon_lbl)

        self.search_input = QLineEdit()
        self.search_input.setObjectName("HeroSearchInput")
        self.search_input.setPlaceholderText("Busca en YouTube, YT Music, Deezer, SoundCloud o pega una URL...")
        self.search_input.returnPressed.connect(self.run_search)
        hero_layout.addWidget(self.search_input, 1)

        self.source_combo = QComboBox()
        self.source_combo.setProperty("class", "M3Input")
        self.source_combo.setMinimumWidth(145)
        hero_layout.addWidget(self.source_combo)

        search_btn = QPushButton("Buscar")
        search_btn.setProperty("class", "FilledBtn")
        search_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        search_btn.clicked.connect(self.run_search)
        hero_layout.addWidget(search_btn)
        top_layout.addWidget(hero_box, 1)

        self.btn_json = QPushButton("  JSON")
        self.btn_json.setProperty("class", "OutlineBtn")
        self.btn_json.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_json.setToolTip("Ver, copiar, exportar o importar JSON (Ctrl+J)")
        self.btn_json.clicked.connect(self.open_json_inspector)
        top_layout.addWidget(self.btn_json)

        self.btn_open_downloads = self._make_icon_btn(
            "Ver todas las descargas (Música/Niki y Videos/Niki)",
            lambda: self._show_section("downloads"),
        )
        top_layout.addWidget(self.btn_open_downloads)
        right_layout.addWidget(self.top_bar)

        self.load_progress = QProgressBar()
        self.load_progress.setObjectName("LoadProgress")
        self.load_progress.setRange(0, 0)
        self.load_progress.setTextVisible(False)
        self.load_progress.hide()
        right_layout.addWidget(self.load_progress)

        # ---- STACK PRINCIPAL: INICIO (0) | FEED (1) | REPRODUCTOR NATIVO (2) | DEPENDENCIAS (3) ----
        self.main_stack = QStackedWidget()
        self.home_page = self._build_home_page()
        self.feed_page = self._build_feed_page()
        self.player_page = self._build_player_page()
        self.deps_page = self._build_deps_page()
        self.main_stack.addWidget(self.home_page)
        self.main_stack.addWidget(self.feed_page)
        self.main_stack.addWidget(self.player_page)
        self.main_stack.addWidget(self.deps_page)
        right_layout.addWidget(self.main_stack, 1)

        # Barra global de estado de descargas (snackbar píldora Material 3)
        self.dl_bar = QWidget()
        dl_outer = QHBoxLayout(self.dl_bar)
        dl_outer.setContentsMargins(20, 4, 20, 10)
        dl_pill = QFrame()
        dl_pill.setObjectName("DownloadBar")
        dl_layout = QHBoxLayout(dl_pill)
        dl_layout.setContentsMargins(16, 9, 16, 9)
        dl_layout.setSpacing(12)
        self.dl_status_label = QLabel("")
        self.dl_status_label.setObjectName("StatusText")
        self.dl_progress = QProgressBar()
        self.dl_progress.setObjectName("DownloadProgress")
        self.dl_progress.setRange(0, 100)
        self.dl_progress.setTextVisible(False)
        self.dl_progress.setFixedWidth(220)
        dl_layout.addWidget(self.dl_status_label, 1)
        dl_layout.addWidget(self.dl_progress)
        dl_outer.addWidget(dl_pill)
        self.dl_bar.hide()
        right_layout.addWidget(self.dl_bar)

        # ---- 3. MINI-PLAYER INFERIOR PERSISTENTE (VISIBLE EN FEED) ----
        self.mini_player_bar = QWidget()
        self.mini_player_bar.setObjectName("MiniPlayerBar")
        self.mini_player_bar.setFixedHeight(68)
        mp_layout = QHBoxLayout(self.mini_player_bar)
        mp_layout.setContentsMargins(16, 8, 16, 8)
        mp_layout.setSpacing(12)

        self.mini_thumb = QLabel()
        self.mini_thumb.setFixedSize(48, 48)
        self.mini_thumb.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.mini_thumb.setCursor(Qt.CursorShape.PointingHandCursor)
        self.mini_thumb.mouseReleaseEvent = lambda e: self.show_player_page() if e.button() == Qt.MouseButton.LeftButton else None
        mp_layout.addWidget(self.mini_thumb)

        mp_info = QVBoxLayout()
        mp_info.setSpacing(1)
        self.mini_title_lbl = QLabel("Nada en reproducción")
        self.mini_title_lbl.setStyleSheet("font-size: 13px; font-weight: 700;")
        self.mini_title_lbl.setCursor(Qt.CursorShape.PointingHandCursor)
        self.mini_title_lbl.mouseReleaseEvent = lambda e: self.show_player_page() if e.button() == Qt.MouseButton.LeftButton else None
        self.mini_sub_lbl = QLabel("Toca para abrir el reproductor nativo")
        self.mini_sub_lbl.setObjectName("StatusText")
        mp_info.addWidget(self.mini_title_lbl)
        mp_info.addWidget(self.mini_sub_lbl)
        mp_layout.addLayout(mp_info, 1)

        self.mini_prev_btn = self._make_icon_btn("Anterior", self.play_prev)
        self.mini_play_btn = QToolButton()
        self.mini_play_btn.setProperty("class", "PlayMiniBtn")
        self.mini_play_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.mini_play_btn.clicked.connect(self.toggle_play_pause)
        self.mini_next_btn = self._make_icon_btn("Siguiente", self.play_next)
        self.mini_open_btn = QPushButton("Abrir reproductor")
        self.mini_open_btn.setProperty("class", "TonalBtn")
        self.mini_open_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.mini_open_btn.clicked.connect(self.show_player_page)

        mp_layout.addWidget(self.mini_prev_btn)
        mp_layout.addWidget(self.mini_play_btn)
        mp_layout.addWidget(self.mini_next_btn)
        mp_layout.addWidget(self.mini_open_btn)
        self.mini_player_bar.hide()
        right_layout.addWidget(self.mini_player_bar)

        self.pip_window = FloatingPipWindow(
            self.palette,
            parent=self,
            docked=(self._pip_mode == "docked"),
        )
        self.pip_window.expand_requested.connect(self.show_player_page)
        self.pip_window.close_requested.connect(self._on_pip_closed)
        self.pip_window.play_toggle_requested.connect(self.toggle_play_pause)
        self.pip_window.prev_requested.connect(self.play_prev)
        self.pip_window.next_requested.connect(self.play_next)
        self.pip_window.mute_toggle_requested.connect(self.toggle_mute)
        self.pip_window.seek_started.connect(self._on_seek_started)
        self.pip_window.seek_preview.connect(self._on_seek_preview)
        self.pip_window.seek_committed.connect(self._on_seek_committed)
        self.pip_window.seek_cancelled.connect(lambda: setattr(self, "_seeking", False))
        self.pip_window.mode_toggle_requested.connect(self._on_pip_mode_toggle_requested)
        self.pip_window.resized_by_user.connect(lambda _w: self._schedule_pip_quality_policy(450))
        self.pip_window.hide()

        root_layout.addWidget(right_col, 1)

        self._rebuild_rail()
        self._rebuild_source_combo()
        self._rebuild_chips_row()

    def _build_home_page(self) -> QWidget:
        scroll = SmoothScrollArea()
        scroll.setWidgetResizable(True)
        self.home_scroll = scroll
        scroll.verticalScrollBar().valueChanged.connect(lambda _v: self._schedule_lazy_thumbs(70))

        container = QWidget()
        container.setObjectName("HomeContainer")
        layout = QVBoxLayout(container)
        layout.setContentsMargins(36, 26, 36, 36)
        layout.setSpacing(24)

        # 1. Encabezado editorial personalizado (saludo + nombre + reloj + botones)
        self.home_header = HomeHeaderBar(self.palette, container)
        self.home_header.set_user_name(str(self.config.data.get("user_name") or ""))
        self.home_header.continue_requested.connect(self._on_home_continue)
        self.home_header.downloads_requested.connect(lambda: self._show_section("downloads"))
        self.home_header.customize_requested.connect(self.open_home_customize_dialog)
        self.home_header.deps_requested.connect(self.show_deps_page)
        layout.addWidget(self.home_header)

        # 2. Hero Bento: Spotlight ambiental + Tarjeta destacada Artista/Canal #1
        self.home_hero_layout = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        self.home_hero_layout.setSpacing(16)

        self.home_spotlight = HomeSpotlightCard(self.palette, container)
        self.home_spotlight.play_requested.connect(lambda it: self.play_item(it, from_list=False))
        self.home_spotlight.remix_requested.connect(self._on_home_spotlight_remix)
        self.home_spotlight.download_requested.connect(self.open_download_dialog)
        self.home_spotlight.favorite_requested.connect(self.toggle_favorite)
        self.home_spotlight.search_requested.connect(self.search_input.setFocus)
        self.home_hero_layout.addWidget(self.home_spotlight, 3)

        self.home_top_artist_card = HomeTopArtistCard(self.palette, container)
        self.home_top_artist_card.open_channel_requested.connect(self._on_home_artist_clicked)
        self.home_top_artist_card.play_mix_requested.connect(self._on_home_artist_mix)
        self.home_hero_layout.addWidget(self.home_top_artist_card, 2)
        layout.addLayout(self.home_hero_layout)

        # 2.5 Estantería editorial: Mixes y Remixes personalizados (3x2 radio infinita)
        self.home_mixes_section = QWidget()
        mix_lay = QVBoxLayout(self.home_mixes_section)
        mix_lay.setContentsMargins(0, 0, 0, 0)
        mix_lay.setSpacing(12)
        mix_hdr = QHBoxLayout()
        mix_title = QLabel("Mixes y Remixes para ti")
        mix_title.setObjectName("HomeSectionLabel")
        mix_hdr.addWidget(mix_title)
        mix_hdr.addStretch(1)
        mix_shuffle_btn = QPushButton("  Lanzar Remix")
        mix_shuffle_btn.setObjectName("HomeLinkBtn")
        mix_shuffle_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        mix_shuffle_btn.clicked.connect(self._on_home_surprise)
        mix_hdr.addWidget(mix_shuffle_btn)
        mix_lay.addLayout(mix_hdr)
        self.home_mixes_grid = QGridLayout()
        self.home_mixes_grid.setSpacing(12)
        mix_lay.addLayout(self.home_mixes_grid)
        layout.addWidget(self.home_mixes_section)

        # 2.8 Vitrina de Insignias de Oyente (estilo YouTube Music) y Logros
        self.home_badges_section = QWidget()
        bdg_lay = QVBoxLayout(self.home_badges_section)
        bdg_lay.setContentsMargins(0, 0, 0, 0)
        bdg_lay.setSpacing(12)
        bdg_hdr = QHBoxLayout()
        bdg_title = QLabel("Insignias de oyente y logros")
        bdg_title.setObjectName("HomeSectionLabel")
        bdg_hdr.addWidget(bdg_title)
        self.home_badges_summary_lbl = QLabel("")
        self.home_badges_summary_lbl.setObjectName("CategoryPill")
        bdg_hdr.addSpacing(8)
        bdg_hdr.addWidget(self.home_badges_summary_lbl)
        bdg_hdr.addStretch(1)
        bdg_lay.addLayout(bdg_hdr)
        self.home_badges_grid = QGridLayout()
        self.home_badges_grid.setSpacing(12)
        bdg_lay.addLayout(self.home_badges_grid)
        self.home_milestones_grid = QGridLayout()
        self.home_milestones_grid.setSpacing(10)
        bdg_lay.addLayout(self.home_milestones_grid)
        layout.addWidget(self.home_badges_section)

        # 3. Franja Bento de estadísticas personales
        self.home_stats_section = QWidget()
        stats_lay = QVBoxLayout(self.home_stats_section)
        stats_lay.setContentsMargins(0, 0, 0, 0)
        stats_lay.setSpacing(0)
        self.home_stats_grid = QGridLayout()
        self.home_stats_grid.setSpacing(12)
        self.home_stat_plays = HomeStatCard("history", "Reproducciones", self.palette)
        self.home_stat_plays.clicked.connect(lambda: self._show_section("history"))
        self.home_stat_favs = HomeStatCard("heart", "Favoritos", self.palette, accent_hex="#E53935")
        self.home_stat_favs.clicked.connect(lambda: self._show_section("favorites"))
        self.home_stat_platform = HomeStatCard("sparkle", "Fuente favorita", self.palette)
        self.home_stat_platform.clicked.connect(
            lambda: self._show_section(self._pick_source_id_for_kind("video"))
        )
        self.home_stat_downloads = HomeStatCard("download", "Descargas", self.palette, accent_hex="#10B981")
        self.home_stat_downloads.clicked.connect(lambda: self._show_section("downloads"))
        self.home_stat_cards = [
            self.home_stat_plays,
            self.home_stat_favs,
            self.home_stat_platform,
            self.home_stat_downloads,
        ]
        stats_lay.addLayout(self.home_stats_grid)
        layout.addWidget(self.home_stats_section)

        # 3.5 Panel editorial: Tu ADN musical (fuentes + ritmo horario)
        self.home_dna_section = QWidget()
        dna_lay = QVBoxLayout(self.home_dna_section)
        dna_lay.setContentsMargins(0, 0, 0, 0)
        dna_lay.setSpacing(12)
        dna_title = QLabel("Tu ADN musical")
        dna_title.setObjectName("HomeSectionLabel")
        dna_lay.addWidget(dna_title)
        self.home_dna_card = HomeDnaCard(self.palette, self.home_dna_section)
        dna_lay.addWidget(self.home_dna_card)
        layout.addWidget(self.home_dna_section)

        # 4. Estantería: Tus artistas y canales más vistos (con avatares reales descargados)
        self.home_artists_section = QWidget()
        art_lay = QVBoxLayout(self.home_artists_section)
        art_lay.setContentsMargins(0, 0, 0, 0)
        art_lay.setSpacing(12)
        art_hdr = QHBoxLayout()
        art_title = QLabel("Tus artistas y canales más vistos")
        art_title.setObjectName("HomeSectionLabel")
        art_hdr.addWidget(art_title)
        art_hdr.addStretch(1)
        art_refresh_btn = QPushButton("Actualizar fotos")
        art_refresh_btn.setObjectName("HomeLinkBtn")
        art_refresh_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        art_refresh_btn.clicked.connect(lambda: self._start_home_profiles_fetch(force=True))
        art_hdr.addWidget(art_refresh_btn)
        art_lay.addLayout(art_hdr)
        self.home_artists_grid = QGridLayout()
        self.home_artists_grid.setSpacing(12)
        art_lay.addLayout(self.home_artists_grid)
        layout.addWidget(self.home_artists_section)

        # 5. Estantería: Recientes
        self.home_recent_section = QWidget()
        rec_lay = QVBoxLayout(self.home_recent_section)
        rec_lay.setContentsMargins(0, 0, 0, 0)
        rec_lay.setSpacing(12)
        rec_hdr = QHBoxLayout()
        self.home_recent_title = QLabel("Recientes")
        self.home_recent_title.setObjectName("HomeSectionLabel")
        rec_hdr.addWidget(self.home_recent_title)
        rec_hdr.addStretch(1)
        rec_all_btn = QPushButton("Ver historial")
        rec_all_btn.setObjectName("HomeLinkBtn")
        rec_all_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        rec_all_btn.clicked.connect(lambda: self._show_section("history"))
        rec_hdr.addWidget(rec_all_btn)
        rec_lay.addLayout(rec_hdr)
        self.home_recent_grid = QGridLayout()
        self.home_recent_grid.setSpacing(14)
        rec_lay.addLayout(self.home_recent_grid)
        layout.addWidget(self.home_recent_section)

        # 6. Historial rápido en línea de tiempo
        self.home_history_section = QWidget()
        hist_outer_lay = QVBoxLayout(self.home_history_section)
        hist_outer_lay.setContentsMargins(0, 0, 0, 0)
        hist_outer_lay.setSpacing(12)
        hist_hdr = QHBoxLayout()
        hist_title = QLabel("Historial reciente")
        hist_title.setObjectName("HomeSectionLabel")
        hist_hdr.addWidget(hist_title)
        hist_hdr.addStretch(1)
        hist_all_btn = QPushButton("Abrir historial completo")
        hist_all_btn.setObjectName("HomeLinkBtn")
        hist_all_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        hist_all_btn.clicked.connect(lambda: self._show_section("history"))
        hist_hdr.addWidget(hist_all_btn)
        hist_outer_lay.addLayout(hist_hdr)

        self.home_history_panel = QFrame()
        self.home_history_panel.setObjectName("HomeHistoryPanel")
        self.home_history_list_lay = QVBoxLayout(self.home_history_panel)
        self.home_history_list_lay.setContentsMargins(8, 8, 8, 8)
        self.home_history_list_lay.setSpacing(2)
        hist_outer_lay.addWidget(self.home_history_panel)
        layout.addWidget(self.home_history_section)

        # 7. Estantería: Favoritos
        self.home_favs_section = QWidget()
        fav_lay = QVBoxLayout(self.home_favs_section)
        fav_lay.setContentsMargins(0, 0, 0, 0)
        fav_lay.setSpacing(12)
        fav_hdr = QHBoxLayout()
        fav_title = QLabel("Favoritos")
        fav_title.setObjectName("HomeSectionLabel")
        fav_hdr.addWidget(fav_title)
        fav_hdr.addStretch(1)
        fav_all_btn = QPushButton("Ver todos")
        fav_all_btn.setObjectName("HomeLinkBtn")
        fav_all_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        fav_all_btn.clicked.connect(lambda: self._show_section("favorites"))
        fav_hdr.addWidget(fav_all_btn)
        fav_lay.addLayout(fav_hdr)
        self.home_favs_grid = QGridLayout()
        self.home_favs_grid.setSpacing(14)
        fav_lay.addLayout(self.home_favs_grid)
        layout.addWidget(self.home_favs_section)

        # 8. Estantería: Tus suscripciones
        self.home_subs_section = QWidget()
        subs_lay = QVBoxLayout(self.home_subs_section)
        subs_lay.setContentsMargins(0, 0, 0, 0)
        subs_lay.setSpacing(12)
        subs_hdr = QHBoxLayout()
        subs_title = QLabel("Tus suscripciones")
        subs_title.setObjectName("HomeSectionLabel")
        subs_hdr.addWidget(subs_title)
        subs_hdr.addStretch(1)
        subs_lay.addLayout(subs_hdr)
        self.home_subs_grid = QGridLayout()
        self.home_subs_grid.setSpacing(12)
        subs_lay.addLayout(self.home_subs_grid)
        layout.addWidget(self.home_subs_section)

        # 9. Explorar por género (píldoras tonales + botón Sorpréndeme)
        self.home_genres_section = QWidget()
        genre_block = QVBoxLayout(self.home_genres_section)
        genre_block.setContentsMargins(0, 0, 0, 0)
        genre_block.setSpacing(12)
        genre_hdr = QHBoxLayout()
        genre_lbl = QLabel("Explorar por género")
        genre_lbl.setObjectName("HomeSectionLabel")
        genre_hdr.addWidget(genre_lbl)
        genre_hdr.addStretch(1)
        self.home_surprise_btn = QPushButton("  Sorpréndeme")
        self.home_surprise_btn.setObjectName("HomeLinkBtn")
        self.home_surprise_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.home_surprise_btn.clicked.connect(self._on_home_surprise)
        genre_hdr.addWidget(self.home_surprise_btn)
        genre_block.addLayout(genre_hdr)
        self.home_moods_grid = QGridLayout()
        self.home_moods_grid.setSpacing(8)
        genre_block.addLayout(self.home_moods_grid)
        layout.addWidget(self.home_genres_section)

        # 10. Fuentes agrupadas (Música 4×2 + Video 3×2 con Añadir — cero tarjetas huérfanas)
        self.home_sources_section = QWidget()
        src_block = QVBoxLayout(self.home_sources_section)
        src_block.setContentsMargins(0, 0, 0, 0)
        src_block.setSpacing(12)
        src_hdr = QHBoxLayout()
        src_lbl = QLabel("Fuentes")
        src_lbl.setObjectName("HomeSectionLabel")
        src_hdr.addWidget(src_lbl)
        src_hdr.addStretch(1)
        src_add_btn = QPushButton("+ Añadir fuente")
        src_add_btn.setObjectName("HomeLinkBtn")
        src_add_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        src_add_btn.clicked.connect(self.open_add_source_dialog)
        src_hdr.addWidget(src_add_btn)
        src_block.addLayout(src_hdr)

        self.home_sources_music_lbl = QLabel("MÚSICA Y AUDIO")
        self.home_sources_music_lbl.setObjectName("HomeGroupSubLabel")
        src_block.addWidget(self.home_sources_music_lbl)
        self.home_sources_music_grid = QGridLayout()
        self.home_sources_music_grid.setSpacing(10)
        src_block.addLayout(self.home_sources_music_grid)

        src_block.addSpacing(4)
        self.home_sources_video_lbl = QLabel("VIDEO Y STREAMING")
        self.home_sources_video_lbl.setObjectName("HomeGroupSubLabel")
        src_block.addWidget(self.home_sources_video_lbl)
        self.home_sources_grid = QGridLayout()
        self.home_sources_grid.setSpacing(10)
        src_block.addLayout(self.home_sources_grid)
        layout.addWidget(self.home_sources_section)

        layout.addStretch(1)
        scroll.setWidget(container)

        self._rebuild_home_sources()
        self._rebuild_home_moods()
        self._refresh_home_dashboard()
        return scroll

    @staticmethod
    def _clear_grid_layout(grid: QGridLayout):
        while grid.count():
            it = grid.takeAt(0)
            w = it.widget()
            if w is not None:
                w.deleteLater()

    def _get_home_widget_prefs(self) -> dict[str, bool]:
        prefs = dict(DEFAULT_HOME_WIDGETS)
        raw = self.config.data.get("home_widgets")
        if isinstance(raw, dict):
            for k in DEFAULT_HOME_WIDGETS:
                if k in raw:
                    prefs[k] = bool(raw[k])
        return prefs

    def _compute_downloads_stats(self) -> tuple[int, int, int, str]:
        music_count = 0
        video_count = 0
        total_bytes = 0
        for folder, is_music in (
            (get_music_downloads_dir(), True),
            (get_video_downloads_dir(), False),
        ):
            allowed = (_AUDIO_EXTS | {".webm"}) if is_music else _VIDEO_EXTS
            if not folder.is_dir():
                continue
            try:
                for p in folder.iterdir():
                    if not p.is_file():
                        continue
                    ext = p.suffix.lower()
                    if ext in _PARTIAL_EXTS or ext not in allowed:
                        continue
                    try:
                        total_bytes += p.stat().st_size
                    except OSError:
                        pass
                    if is_music:
                        music_count += 1
                    else:
                        video_count += 1
            except OSError:
                continue
        size_txt = _format_bytes_human(total_bytes).lstrip("~") or "0 MB"
        return music_count + video_count, music_count, video_count, size_txt

    def _current_metrics(self) -> ResponsiveMetrics:
        scr = self.screen() or QApplication.primaryScreen()
        dpi_ratio = float(scr.devicePixelRatio()) if scr is not None else 1.0
        return ResponsiveMetrics(self.width(), self.height(), dpi_ratio=dpi_ratio)

    def _relayout_home_stats(self):
        m = self._current_metrics()
        if hasattr(self, "home_header"):
            self.home_header.set_compact(m.is_compact)
        if hasattr(self, "home_hero_layout"):
            self.home_hero_layout.setDirection(
                QBoxLayout.Direction.TopToBottom if m.width < 980 else QBoxLayout.Direction.LeftToRight
            )
        if hasattr(self, "home_stats_grid") and self.home_stat_cards:
            cols = m.home_stat_cols
            if cols != self._last_home_stat_cols:
                self._last_home_stat_cols = cols
                while self.home_stats_grid.count():
                    self.home_stats_grid.takeAt(0)
                for idx, card in enumerate(self.home_stat_cards):
                    self.home_stats_grid.addWidget(card, idx // cols, idx % cols)

    def _rebuild_home_sources(self):
        if not hasattr(self, "home_sources_grid"):
            return
        self._clear_grid_layout(self.home_sources_grid)
        if hasattr(self, "home_sources_music_grid"):
            self._clear_grid_layout(self.home_sources_music_grid)
        self.home_source_cards.clear()
        sources = self.config.all_sources
        music_sources = [s for s in sources if "mús" in str(s.get("category") or "").lower() or "music" in str(s.get("category") or "").lower()]
        video_sources = [s for s in sources if s not in music_sources]

        m = self._current_metrics()
        m_cols = 4 if m.width >= 1060 else (2 if m.width >= 680 else 1)
        v_cols = 3 if m.width >= 960 else (2 if m.width >= 680 else 1)
        self._last_home_source_cols = m_cols

        if hasattr(self, "home_sources_music_grid") and music_sources:
            self.home_sources_music_lbl.show()
            for c in range(m_cols):
                self.home_sources_music_grid.setColumnStretch(c, 1)
            for idx, src in enumerate(music_sources):
                card = HomeSourceCard(src, self.palette, is_add_card=False)
                card.clicked.connect(self._on_home_source_clicked)
                self.home_sources_music_grid.addWidget(card, idx // m_cols, idx % m_cols)
                self.home_source_cards.append(card)
        elif hasattr(self, "home_sources_music_lbl"):
            self.home_sources_music_lbl.hide()

        for c in range(v_cols):
            self.home_sources_grid.setColumnStretch(c, 1)
        v_entries: list[tuple[dict, bool]] = [(s, False) for s in video_sources]
        v_entries.append(({}, True))
        for idx, (src, is_add) in enumerate(v_entries):
            card = HomeSourceCard(src, self.palette, is_add_card=is_add)
            card.clicked.connect(self._on_home_source_clicked)
            self.home_sources_grid.addWidget(card, idx // v_cols, idx % v_cols)
            self.home_source_cards.append(card)

    def _rebuild_home_moods(self):
        if not hasattr(self, "home_moods_grid"):
            return
        self._clear_grid_layout(self.home_moods_grid)
        self.home_mood_cards.clear()
        m = self._current_metrics()
        cols = 6 if m.width >= 1180 else (4 if m.width >= 820 else (3 if m.width >= 640 else 2))
        self._last_home_mood_cols = cols
        for idx, genre in enumerate(HOME_GENRES):
            pill = HomeGenrePill(genre)
            pill.genre_clicked.connect(self._on_home_mood_clicked)
            self.home_moods_grid.addWidget(pill, idx // cols, idx % cols)
            self.home_mood_cards.append(pill)

    def _populate_home_shelf(self, grid: QGridLayout, items: list[dict], cols: int):
        self._clear_grid_layout(grid)
        safe_cols = max(1, int(cols))
        for c in range(safe_cols):
            grid.setColumnStretch(c, 1)
        for idx, it in enumerate(items):
            mcard = HomeMiniMediaCard(it, self.palette)
            mcard.play_requested.connect(lambda item: self.play_item(item, from_list=False))
            grid.addWidget(mcard, idx // safe_cols, idx % safe_cols)
            self.home_mini_cards.append(mcard)
        self._schedule_lazy_thumbs(80)
        if 0 < len(items) < safe_cols:
            for empty_c in range(len(items), safe_cols):
                spacer = QWidget()
                spacer.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
                spacer.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Ignored)
                grid.addWidget(spacer, 0, empty_c)

    def _detach_home_profiles_worker(self):
        worker = self._home_profiles_worker
        self._home_profiles_worker = None
        if worker is not None:
            self._retire_worker(
                worker,
                worker.profile_ready,
                self._on_home_artist_profile_ready,
                self._pending_home_profile_workers,
            )

    def _start_home_profiles_fetch(self, force: bool = False):
        if not self._home_top_artists:
            return
        self._detach_home_profiles_worker()
        worker = HomeArtistProfilesThread(
            self._home_top_artists[:6],
            self._home_profiles_cache,
            force_refresh=force,
            parent=self,
        )
        worker.profile_ready.connect(self._on_home_artist_profile_ready, Qt.ConnectionType.QueuedConnection)
        self._home_profiles_worker = worker
        worker.start()

    def _on_home_artist_profile_ready(self, artist_key: str, profile: dict):
        if not artist_key or not isinstance(profile, dict):
            return
        self._home_profiles_cache[artist_key] = profile
        _save_home_profiles_cache(self._home_profiles_cache)
        self.library.update_artist_profile(artist_key, profile)

        av_url = str(profile.get("avatar") or "").strip()
        av_pm = self.thumb_cache.request(av_url, 180, 180) if av_url else None

        for ent in self._home_top_artists:
            if ent.get("key") == artist_key:
                if profile.get("name"):
                    ent["name"] = profile["name"]
                if profile.get("channel_url"):
                    ent["channel_url"] = profile["channel_url"]
                if av_url:
                    ent["avatar"] = av_url
                if profile.get("subscribers_text"):
                    ent["subscribers_text"] = profile["subscribers_text"]

        if (
            self._home_top_artists
            and self._home_top_artists[0].get("key") == artist_key
            and hasattr(self, "home_top_artist_card")
        ):
            insights_now = self.library.get_home_insights(limit_artists=1)
            total_plays = int(insights_now.get("total_plays") or len(self.library.data.get("history", [])))
            self.home_top_artist_card.set_artist(self._home_top_artists[0], total_plays=total_plays, pm=av_pm)

        for tile in self.home_creator_tiles:
            if tile.data.get("key") == artist_key:
                if profile.get("channel_url"):
                    tile.data["channel_url"] = profile["channel_url"]
                if av_url:
                    tile.thumb_url = av_url
                    if av_pm is not None:
                        tile.set_thumbnail_pixmap(av_pm)

        for bcard in self.home_badge_cards:
            if bcard.data.get("key") == artist_key:
                if profile.get("channel_url"):
                    bcard.data["channel_url"] = profile["channel_url"]
                if av_url:
                    bcard.thumb_url = av_url
                    if av_pm is not None:
                        bcard.set_thumbnail_pixmap(av_pm)

        prof_ch_low = str(profile.get("channel_url") or "").strip().lower()
        for stile in self.home_sub_tiles:
            if stile.data.get("key") == artist_key or (
                prof_ch_low and str(stile.data.get("channel_url") or "").strip().lower() == prof_ch_low
            ):
                if av_url:
                    stile.thumb_url = av_url
                    if av_pm is not None:
                        stile.set_thumbnail_pixmap(av_pm)

    def _refresh_home_dashboard(self):
        if not hasattr(self, "home_page"):
            return
        prefs = self._get_home_widget_prefs()
        favs = list(self.library.data.get("favorites", []))
        hist = list(self.library.data.get("history", []))
        subs = self.library.get_subscriptions()
        dl_total, dl_music, dl_video, dl_size = self._compute_downloads_stats()
        missing_deps = count_missing_essentials()
        insights = self.library.get_home_insights(limit_artists=8)
        ranked_artists = list(insights.get("ranked_artists") or [])
        total_plays_life = int(insights.get("total_plays") or 0)
        total_dur_text = _format_listen_duration(int(insights.get("total_duration_sec") or 0))
        self._home_top_artists = ranked_artists

        self.home_header.set_user_name(str(self.config.data.get("user_name") or ""))
        self.home_header.set_summary(len(favs), len(hist), dl_total, dl_size, missing_deps)
        self._relayout_home_stats()

        # Spotlight
        spot_item = self.current_playing_item or (hist[0] if hist else (favs[0] if favs else None))
        if spot_item is not None:
            kicker = (
                "REPRODUCIENDO AHORA"
                if self.current_playing_item is spot_item
                else ("RETOMAR REPRODUCCIÓN" if hist else "FAVORITO")
            )
            turl = str(spot_item.get("thumbnail") or "").strip()
            pm = self.thumb_cache.request(turl, MediaCard.THUMB_W, MediaCard.THUMB_H) if turl else None
            self.home_spotlight.set_item(
                spot_item,
                kicker=kicker,
                pm=pm,
                is_fav=self.library.is_favorite(spot_item),
            )
            self.home_header.set_continue_visible(True)
        else:
            self.home_spotlight.set_item(None)
            self.home_header.set_continue_visible(False)

        # Top Artist Card
        show_top_artist = bool(prefs.get("top_artist", True))
        self.home_top_artist_card.setVisible(show_top_artist)
        if show_top_artist:
            top_a = ranked_artists[0] if ranked_artists else None
            av_url = str((top_a or {}).get("avatar") or (top_a or {}).get("fallback_thumb") or "").strip()
            av_pm = self.thumb_cache.request(av_url, 180, 180) if av_url else None
            self.home_top_artist_card.set_artist(top_a, total_plays=total_plays_life, pm=av_pm)

        # Mixes y Remixes personalizados (3x2 editorial oscuro)
        m = self._current_metrics()
        if hasattr(self, "home_mixes_grid"):
            self._clear_grid_layout(self.home_mixes_grid)
            self._home_mix_cards.clear()
            show_mixes = bool(prefs.get("mixes", True))
            self.home_mixes_section.setVisible(show_mixes)
            if show_mixes:
                mix_specs = NikiRecommendEngine.build_home_mix_cards(hist, favs, subs)
                mix_cols = 3 if m.width >= 1040 else (2 if m.width >= 680 else 1)
                for c in range(6):
                    self.home_mixes_grid.setColumnStretch(c, 1 if c < mix_cols else 0)
                for idx, m_spec in enumerate(mix_specs):
                    mc = HomeMixCard(m_spec, self.home_mixes_section)
                    mc.clicked.connect(self._on_home_mix_card_clicked)
                    self.home_mixes_grid.addWidget(mc, idx // mix_cols, idx % mix_cols)
                    self._home_mix_cards.append(mc)

        # Insignias de Oyente (estilo YouTube Music) y Logros
        if hasattr(self, "home_badges_grid"):
            self._clear_grid_layout(self.home_badges_grid)
            self._clear_grid_layout(self.home_milestones_grid)
            self.home_badge_cards.clear()
            self.home_milestone_pills.clear()
            show_badges = bool(prefs.get("badges", True))
            self.home_badges_section.setVisible(show_badges)
            if show_badges:
                b_cols = 3 if m.width >= 1060 else (2 if m.width >= 720 else 1)
                for c in range(4):
                    self.home_badges_grid.setColumnStretch(c, 1 if c < b_cols else 0)
                badge_artists = ranked_artists[:3]
                for idx, ent in enumerate(badge_artists):
                    p_cnt = int(ent.get("plays") or 0)
                    f_cnt = int(ent.get("favs") or 0)
                    d_sec = int(ent.get("duration_sec") or 0)
                    sh_pct = int(round((p_cnt * 100.0) / max(1, total_plays_life))) if total_plays_life > 0 else 0
                    badge = _compute_artist_badge(p_cnt, f_cnt, d_sec, sh_pct)
                    bcard = HomeFanBadgeCard(ent, badge, sh_pct, self.palette, self.home_badges_section)
                    bcard.clicked.connect(self._on_home_artist_mix)
                    self.home_badges_grid.addWidget(bcard, idx // b_cols, idx % b_cols)
                    self.home_badge_cards.append(bcard)

                milestones = _compute_listener_milestones(insights, dl_total, len(subs))
                unlocked_n = sum(1 for ms in milestones if ms["unlocked"])
                self.home_badges_summary_lbl.setText(f"{len(badge_artists)} insignias · {unlocked_n}/{len(milestones)} logros")
                ms_cols = 3 if m.width >= 1020 else (2 if m.width >= 660 else 1)
                for c in range(4):
                    self.home_milestones_grid.setColumnStretch(c, 1 if c < ms_cols else 0)
                for idx, ms in enumerate(milestones):
                    pill = HomeMilestonePill(ms, self.palette, self.home_badges_section)
                    self.home_milestones_grid.addWidget(pill, idx // ms_cols, idx % ms_cols)
                    self.home_milestone_pills.append(pill)

        # Stats Row
        show_stats = bool(prefs.get("stats", True))
        self.home_stats_section.setVisible(show_stats)
        if show_stats:
            sub_parts: list[str] = []
            streak_d = int(insights.get("streak_days") or 0)
            plays_today = int(insights.get("plays_today") or 0)
            if streak_d >= 2:
                sub_parts.append(f"Racha {streak_d}d")
            elif plays_today > 0:
                sub_parts.append(f"Hoy: {plays_today}")
            sub_parts.append(total_dur_text)
            sub_parts.append(f"{int(insights.get('unique_artists') or 0)} artistas")
            self.home_stat_plays.set_data(
                str(total_plays_life),
                " · ".join(sub_parts),
            )
            self.home_stat_favs.set_data(
                str(int(insights.get("total_favorites") or len(favs))),
                f"{len(subs)} suscripción" if len(subs) == 1 else (f"{len(subs)} suscripciones" if subs else "Guardados en tu biblioteca"),
            )
            top_plat_pct = int(insights.get("top_platform_pct") or 0)
            self.home_stat_platform.set_data(
                str(insights.get("top_platform_name") or "—"),
                f"{top_plat_pct}% de tus plays" if total_plays_life > 0 else "Sin reproducciones aún",
                accent_hex=str(insights.get("top_platform_color") or "") or self.palette["primary"],
                progress_pct=top_plat_pct if total_plays_life > 0 else -1,
            )
            vid_word = "video" if dl_video == 1 else "videos"
            self.home_stat_downloads.set_data(
                str(dl_total),
                f"{dl_music} música · {dl_video} {vid_word} · {dl_size}",
            )

        # Tu ADN Musical (Plataformas + Ritmo horario)
        if hasattr(self, "home_dna_section") and self.home_dna_card is not None:
            show_dna = bool(prefs.get("dna", True)) and bool(hist)
            self.home_dna_section.setVisible(show_dna)
            if show_dna:
                self.home_dna_card.set_dna(_compute_home_dna(hist, fallback_color=self.palette["primary"]))

        # Top Artists Shelf
        self._clear_grid_layout(self.home_artists_grid)
        self.home_creator_tiles.clear()
        a_cols = 6 if m.width >= 1320 else (4 if m.width >= 900 else (3 if m.width >= 680 else 2))
        if prefs.get("top_artists", True) and ranked_artists:
            shown_artists = ranked_artists[:a_cols]
            use_cols = max(1, min(a_cols, len(shown_artists)))
            for c in range(6):
                self.home_artists_grid.setColumnStretch(c, 1 if c < use_cols else 0)
            for idx, ent in enumerate(shown_artists):
                plays = int(ent.get("plays") or 0)
                fav_n = int(ent.get("favs") or 0)
                d_sec = int(ent.get("duration_sec") or 0)
                sh_pct = int(round((plays * 100.0) / max(1, total_plays_life))) if total_plays_life > 0 else 0
                badge = _compute_artist_badge(plays, fav_n, d_sec, sh_pct)
                sub_txt = f"{plays} repr." if plays > 0 else f"{fav_n} fav."
                tile = HomeCreatorTile(ent, self.palette, subtitle=sub_txt, rank=idx + 1, badge=badge)
                tile.clicked.connect(self._on_home_artist_clicked)
                self.home_artists_grid.addWidget(tile, 0, idx)
                self.home_creator_tiles.append(tile)
            self.home_artists_section.show()
        else:
            self.home_artists_section.hide()

        # Recent shelf
        self.home_mini_cards.clear()
        rec_cols = m.home_recent_cols
        self._last_home_recent_cols = rec_cols
        spot_key = self._item_dedup_key(spot_item) if spot_item is not None else ""
        recent_items = [x for x in hist if self._item_dedup_key(x) != spot_key][:4]
        if not recent_items and hist:
            recent_items = hist[:4]
        if prefs.get("recent", True) and recent_items:
            self.home_recent_title.setText("Recientes")
            self._populate_home_shelf(self.home_recent_grid, recent_items, rec_cols)
            self.home_recent_section.show()
        else:
            self._clear_grid_layout(self.home_recent_grid)
            self.home_recent_section.hide()

        shown_keys = {self._item_dedup_key(x) for x in recent_items}
        if spot_key:
            shown_keys.add(spot_key)

        # History timeline feed (elements not duplicated in Spotlight/Recientes when possible)
        while self.home_history_list_lay.count():
            it_l = self.home_history_list_lay.takeAt(0)
            w = it_l.widget()
            if w is not None:
                w.deleteLater()
        self.home_history_rows.clear()
        if prefs.get("history_feed", True) and hist:
            timeline_items = [x for x in hist if self._item_dedup_key(x) not in shown_keys][:6]
            if not timeline_items:
                timeline_items = hist[:5]
            last_idx = len(timeline_items)
            for i_row, h_item in enumerate(timeline_items, start=1):
                hrow = HomeHistoryRow(
                    i_row,
                    h_item,
                    self.library.is_favorite(h_item),
                    self.palette,
                    show_divider=(i_row < last_idx),
                )
                hrow.play_requested.connect(lambda item: self.play_item(item, from_list=False))
                hrow.favorite_requested.connect(self.toggle_favorite)
                self.home_history_list_lay.addWidget(hrow)
                self.home_history_rows.append(hrow)
            self.home_history_section.show()
        else:
            self.home_history_section.hide()

        # Favorites shelf
        fav_shelf = [x for x in favs if self._item_dedup_key(x) not in shown_keys][:4]
        if not fav_shelf and favs:
            fav_shelf = favs[:4]
        if prefs.get("favorites", True) and fav_shelf:
            self._populate_home_shelf(self.home_favs_grid, fav_shelf, rec_cols)
            self.home_favs_section.show()
        else:
            self._clear_grid_layout(self.home_favs_grid)
            self.home_favs_section.hide()

        # Subscriptions shelf (balanced horizontal capsules — zero empty dead space)
        self._clear_grid_layout(self.home_subs_grid)
        self.home_sub_tiles.clear()
        if prefs.get("subscriptions", True) and subs:
            max_s_cols = 4 if m.width >= 1180 else (3 if m.width >= 860 else (2 if m.width >= 600 else 1))
            shown_subs = subs[: max_s_cols * 2]
            use_s_cols = max(1, min(max_s_cols, len(shown_subs)))
            for c in range(use_s_cols):
                self.home_subs_grid.setColumnStretch(c, 1)
            for idx, sub in enumerate(shown_subs):
                if not isinstance(sub, dict):
                    continue
                s_data = {
                    "key": str(sub.get("url") or sub.get("name") or "").lower(),
                    "name": str(sub.get("name") or "Canal"),
                    "channel_url": str(sub.get("url") or ""),
                    "avatar": str(sub.get("avatar") or ""),
                    "fallback_thumb": "",
                    "platform_color": self.palette["primary"],
                }
                stile = HomeSubscriptionPill(
                    s_data,
                    self.palette,
                    subtitle=str(sub.get("subscribers_text") or "Suscrito"),
                )
                stile.clicked.connect(self._on_home_artist_clicked)
                self.home_subs_grid.addWidget(stile, idx // use_s_cols, idx % use_s_cols)
                self.home_sub_tiles.append(stile)
            self.home_subs_section.show()
        else:
            self.home_subs_section.hide()

        self.home_genres_section.setVisible(bool(prefs.get("genres", True)))
        self.home_sources_section.setVisible(bool(prefs.get("sources", True)))
        self._schedule_lazy_thumbs(100)

        if ranked_artists and (prefs.get("top_artist", True) or prefs.get("top_artists", True)):
            self._start_home_profiles_fetch(force=False)

    def _on_home_artist_clicked(self, artist: dict):
        if not isinstance(artist, dict):
            return
        ch_url = str(artist.get("channel_url") or "").strip()
        name = str(artist.get("name") or "").strip()
        if ch_url:
            self.open_channel_catalog(ch_url, name or "Canal")
            return
        if name:
            src_id = self._pick_source_id_for_kind("video")
            idx = self.source_combo.findData(src_id)
            if idx >= 0:
                self.source_combo.setCurrentIndex(idx)
            self.search_input.setText(name)
            self.run_search()

    def _on_home_spotlight_remix(self, item: dict):
        if not isinstance(item, dict):
            return
        artist_name = str(item.get("artist") or "").strip()
        self._start_automix_radio(
            mode="autoplay",
            seed_item=item,
            artist_name=artist_name,
            mode_label=f"Remix · {artist_name}" if artist_name else "Remix en vivo",
            play_immediately=True,
        )

    def _on_home_mix_card_clicked(self, spec: dict):
        mode = str((spec or {}).get("mode") or "daily")
        artist_name = str((spec or {}).get("artist_name") or "").strip()
        label = str((spec or {}).get("title") or "Mix infinito")
        if mode == "favorites":
            favs = [x for x in list(self.library.data.get("favorites", [])) if isinstance(x, dict)]
            if favs:
                self._session_rng.shuffle(favs)
                self.queue = favs
                self.queue_index = 0
                self.play_item(favs[0], from_list=False)
                self._start_automix_radio(
                    mode="discover",
                    seed_item=favs[0],
                    mode_label=label,
                    play_immediately=False,
                )
                return
            mode = "discover"
        self._start_automix_radio(
            mode=mode,
            seed_item=None,
            artist_name=artist_name,
            mode_label=label,
            play_immediately=True,
        )

    def _on_home_artist_mix(self, artist: dict):
        if not isinstance(artist, dict):
            return
        artist_name = str(artist.get("name") or "").strip()
        items = list(artist.get("items") or [])
        unique_items: list[dict] = []
        seen: set[str] = set()
        for it in items:
            k = self._item_dedup_key(it)
            if k not in seen:
                seen.add(k)
                unique_items.append(it)
        if unique_items:
            self._session_rng.shuffle(unique_items)
            self.queue = unique_items
            self.queue_index = 0
            self.play_item(unique_items[0], from_list=False)
            self._start_automix_radio(
                mode="artist",
                seed_item=unique_items[0],
                artist_name=artist_name,
                mode_label=f"Radio · {artist_name}" if artist_name else "Radio del artista",
                play_immediately=False,
            )
        elif artist_name:
            self._start_automix_radio(
                mode="artist",
                seed_item=None,
                artist_name=artist_name,
                mode_label=f"Radio · {artist_name}",
                play_immediately=True,
            )
        else:
            self._on_home_artist_clicked(artist)

    def _on_home_surprise(self):
        self._start_automix_radio(
            mode="surprise",
            seed_item=None,
            mode_label="Remix Sorpresa",
            play_immediately=True,
        )

    def open_home_customize_dialog(self):
        self._hide_video_overlay()
        dlg = HomeCustomizeDialog(self.config, self.palette, self)
        dlg.theme_changed.connect(self.set_theme)
        dlg.accent_changed.connect(self.set_accent)
        dlg.settings_changed.connect(self._on_home_custom_saved)
        dlg.refresh_avatars_requested.connect(lambda: self._start_home_profiles_fetch(force=True))
        dlg.clear_history_requested.connect(self._clear_home_history)
        dlg.exec()

    def _on_home_custom_saved(self, user_name: str, widgets: dict):
        self.config.data["user_name"] = str(user_name or "").strip()[:32]
        self.config.data["home_widgets"] = dict(widgets or DEFAULT_HOME_WIDGETS)
        self.config.save()
        self._refresh_home_dashboard()

    def _clear_home_history(self):
        if hasattr(self.library, "clear_history"):
            self.library.clear_history()
        else:
            self.library.data["history"] = []
            if hasattr(self.library, "save"):
                self.library.save()
        self._refresh_home_dashboard()

    def _on_home_clock_tick(self):
        if hasattr(self, "home_page") and self.main_stack.currentWidget() == self.home_page:
            self.home_header.refresh_clock()

    def _pick_source_id_for_kind(self, kind_pref: str) -> str:
        sources = self.config.all_sources
        if not sources:
            return DEFAULT_SOURCES[0]["id"]
        if kind_pref == "music":
            for s in sources:
                hay = f"{s.get('id', '')} {s.get('category', '')} {s.get('full_name', '')}".lower()
                if "music" in hay or "música" in hay or "deezer" in hay or "soundcloud" in hay:
                    return str(s["id"])
        else:
            for s in sources:
                if str(s.get("id") or "").lower() == "youtube":
                    return str(s["id"])
            for s in sources:
                if "video" in str(s.get("category") or "").lower():
                    return str(s["id"])
        return str(sources[0]["id"])

    def _on_home_source_clicked(self, src_id: str):
        if src_id == "__add__":
            self.open_add_source_dialog()
            return
        self._show_section(src_id)

    def _on_home_mood_clicked(self, mood: dict):
        src_id = self._pick_source_id_for_kind(str(mood.get("kind") or "video"))
        idx = self.source_combo.findData(src_id)
        if idx >= 0:
            self.source_combo.setCurrentIndex(idx)
        self.search_input.setText(str(mood.get("query") or mood.get("title") or ""))
        self.run_search()

    def _on_home_continue(self):
        hist = list(self.library.data.get("history", []))
        favs = list(self.library.data.get("favorites", []))
        target = self.current_playing_item or (hist[0] if hist else (favs[0] if favs else None))
        if target is not None:
            self.play_item(target, from_list=False)
        else:
            self.search_input.setFocus()

    def _update_home_theme(self):
        if not hasattr(self, "home_page"):
            return
        self.home_header.update_theme(self.palette)
        self.home_spotlight.update_theme(self.palette)
        if hasattr(self, "home_top_artist_card"):
            self.home_top_artist_card.update_theme(self.palette)
        if hasattr(self, "home_surprise_btn"):
            self.home_surprise_btn.setIcon(make_icon("shuffle", self.palette["primary"], 14))
        for sc in self.home_stat_cards:
            sc.update_theme(self.palette)
        for bc in self.home_badge_cards:
            bc.update_theme(self.palette)
        for mp in self.home_milestone_pills:
            mp.update_theme(self.palette)
        if self.home_dna_card is not None:
            self.home_dna_card.update_theme(self.palette)
        for ct in self.home_creator_tiles:
            ct.update_theme(self.palette)
        for st in self.home_sub_tiles:
            st.update_theme(self.palette)
        for hr in self.home_history_rows:
            hr.update_theme(self.palette)
        for c in self.home_source_cards:
            c.update_theme(self.palette)
        for c in self.home_mini_cards:
            c.update_theme(self.palette)

    def _build_feed_page(self) -> QWidget:
        scroll = SmoothScrollArea()
        scroll.setWidgetResizable(True)
        self.feed_scroll = scroll
        scroll.verticalScrollBar().valueChanged.connect(self._on_feed_scroll)
        container = QWidget()
        container.setObjectName("FeedContainer")
        layout = QVBoxLayout(container)
        layout.setContentsMargins(28, 20, 28, 24)
        layout.setSpacing(14)

        self.feed_header_widget = QWidget()
        header_row = QHBoxLayout(self.feed_header_widget)
        header_row.setContentsMargins(0, 0, 0, 0)
        tcol = QVBoxLayout()
        tcol.setSpacing(2)
        self.title_lbl = QLabel("Explorar")
        self.title_lbl.setObjectName("SectionTitle")
        self.subtitle_lbl = QLabel("Cliente 100% nativo en PyQt6 · Búsquedas en JSON con miniaturas")
        self.subtitle_lbl.setObjectName("SubTitle")
        tcol.addWidget(self.title_lbl)
        tcol.addWidget(self.subtitle_lbl)
        header_row.addLayout(tcol)
        header_row.addStretch()

        self.add_source_btn = QPushButton("  Añadir fuente JSON")
        self.add_source_btn.setProperty("class", "TonalBtn")
        self.add_source_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.add_source_btn.clicked.connect(self.open_add_source_dialog)
        header_row.addWidget(self.add_source_btn, alignment=Qt.AlignmentFlag.AlignVCenter)
        layout.addWidget(self.feed_header_widget)

        self.chips_row_widget = QWidget()
        self.chips_row = QHBoxLayout(self.chips_row_widget)
        self.chips_row.setContentsMargins(0, 0, 0, 0)
        self.chips_row.setSpacing(8)
        layout.addWidget(self.chips_row_widget)

        self.channel_hero = ChannelHeroHeader(self.palette, container)
        self.channel_hero.back_clicked.connect(self._go_back_from_channel)
        self.channel_hero.subscribe_clicked.connect(self._toggle_channel_hero_sub)
        self.channel_hero.open_external_clicked.connect(self._open_channel_hero_external)
        self.channel_hero.hide()
        layout.addWidget(self.channel_hero)

        self.channel_banner = QFrame()
        self.channel_banner.setObjectName("ChannelBanner")
        cb_lay = QHBoxLayout(self.channel_banner)
        cb_lay.setContentsMargins(16, 12, 16, 12)
        cb_lay.setSpacing(12)
        cb_info = QVBoxLayout()
        cb_info.setSpacing(2)
        self.channel_banner_title = QLabel("Canal detectado")
        self.channel_banner_title.setStyleSheet("font-size: 14px; font-weight: 700;")
        self.channel_banner_sub = QLabel("Explora todos los videos publicados por este canal")
        self.channel_banner_sub.setObjectName("SubTitle")
        cb_info.addWidget(self.channel_banner_title)
        cb_info.addWidget(self.channel_banner_sub)
        cb_lay.addLayout(cb_info, 1)
        self.open_channel_btn = QPushButton("Ver canal completo")
        self.open_channel_btn.setProperty("class", "FilledBtn")
        self.open_channel_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.open_channel_btn.clicked.connect(self._on_channel_banner_clicked)
        cb_lay.addWidget(self.open_channel_btn)
        self.channel_banner.hide()
        layout.addWidget(self.channel_banner)

        self.cards_grid = QGridLayout()
        self.cards_grid.setSpacing(14)
        layout.addLayout(self.cards_grid)

        self.load_more_btn = QPushButton("Cargar más resultados")
        self.load_more_btn.setProperty("class", "TonalBtn")
        self.load_more_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.load_more_btn.setMinimumHeight(40)
        self.load_more_btn.clicked.connect(self.load_more_results)
        self.load_more_btn.hide()
        layout.addWidget(self.load_more_btn, alignment=Qt.AlignmentFlag.AlignCenter)

        self.empty_lbl = QLabel("")
        self.empty_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_lbl.setWordWrap(True)
        self.empty_lbl.setStyleSheet("padding: 46px 20px; font-size: 14px;")
        self.empty_lbl.hide()
        layout.addWidget(self.empty_lbl)

        layout.addStretch()
        scroll.setWidget(container)
        return scroll

    def _build_player_page(self) -> QWidget:
        page = QWidget()
        page.setObjectName("PlayerContainer")
        outer = QVBoxLayout(page)
        outer.setContentsMargins(18, 12, 18, 14)
        outer.setSpacing(12)
        self.player_outer_layout = outer

        # Cabecera del reproductor
        self.player_header_widget = QWidget()
        self.player_header = QHBoxLayout(self.player_header_widget)
        self.player_header.setContentsMargins(0, 0, 0, 0)
        self.btn_back_feed = QPushButton("  Volver")
        self.btn_back_feed.setProperty("class", "OutlineBtn")
        self.btn_back_feed.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_back_feed.clicked.connect(self._go_back_from_player)
        self.player_header.addWidget(self.btn_back_feed)
        self.player_header.addStretch()

        q_lbl = QLabel("Calidad:")
        q_lbl.setObjectName("StatusText")
        self.player_header.addWidget(q_lbl)
        self.stream_quality_combo = QComboBox()
        self.stream_quality_combo.setProperty("class", "M3Input")
        self.stream_quality_combo.setMinimumWidth(140)
        for label, key in (
            ("4K 2160p60", "2160p60"),
            ("4K 2160p", "2160p"),
            ("2K 1440p60", "1440p60"),
            ("2K 1440p", "1440p"),
            ("1080p60", "1080p60"),
            ("Video 1080p", "1080p"),
            ("720p60", "720p60"),
            ("Video 720p", "720p"),
            ("Video 480p", "480p"),
            ("Video 360p", "360p"),
            ("Solo Audio", "audio"),
        ):
            self.stream_quality_combo.addItem(label, key)
        current_q = str(self.config.data.get("stream_quality", "1080p"))
        if current_q == "auto":
            current_q = "1080p"
        idx = self.stream_quality_combo.findData(current_q)
        self.stream_quality_combo.setCurrentIndex(max(0, idx))
        self.stream_quality_combo.currentIndexChanged.connect(self._on_player_quality_changed)
        self.player_header.addWidget(self.stream_quality_combo)
        self.player_header_widget.hide()
        outer.addWidget(self.player_header_widget)

        # Cuerpo adaptativo: 2 columnas en pantallas anchas, apilado vertical en < 960px (640x480)
        body = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        body.setSpacing(16)
        self.player_body_layout = body

        self.player_left_container = QWidget()
        self.player_left_container.setObjectName("PlayerLeftContainer")
        left = QVBoxLayout(self.player_left_container)
        self.player_left_layout = left
        left.setContentsMargins(0, 0, 0, 0)
        left.setSpacing(12)

        # Escenario de VIDEO nativo (0 bordes, 0 marcos)
        self.video_frame = QFrame()
        self.video_frame.setObjectName("VideoStage")
        self.video_frame.setFrameShape(QFrame.Shape.NoFrame)
        self.video_frame.setLineWidth(0)
        self.video_frame.setMinimumHeight(180)
        self.vf_lay = QVBoxLayout(self.video_frame)
        self.vf_lay.setContentsMargins(0, 0, 0, 0)
        self.vf_lay.setSpacing(0)
        vid_host_parent = self.centralWidget() or self
        if _ACTIVE_PLAYER_ENGINE == "vlc":
            self.video_widget = VlcVideoWidget(vid_host_parent)
            self.video_widget.hide()
        elif _ACTIVE_PLAYER_ENGINE == "pyav":
            self.video_widget = RoundedVideoView(vid_host_parent, corner_radius=22.0, attach_video_sink=False)
            self.video_widget.hide()
        elif VIDEO_WIDGET_AVAILABLE:
            self.video_widget = FittedVideoContainer(vid_host_parent, corner_radius=20.0)
            self.video_widget.hide()
        elif VIDEO_SINK_AVAILABLE:
            self.video_widget = RoundedVideoView(vid_host_parent, corner_radius=22.0)
            self.video_widget.hide()
        else:
            self.video_widget = None
            no_v = QLabel("Reproductor de video no disponible en esta instalación de PyQt6.")
            no_v.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self.vf_lay.addWidget(no_v)
        if self.video_widget is not None:
            self.video_widget.setMouseTracking(True)
            self.video_widget.installEventFilter(self)
            if isinstance(self.video_widget, VlcVideoWidget):
                self.video_widget.surface.setMouseTracking(True)
                self.video_widget.surface.installEventFilter(self)
        self.video_frame.hide()
        left.addWidget(self.video_frame, 1)

        # Escenario de AUDIO estilo YouTube Music Android
        self.audio_frame = QFrame()
        self.audio_frame.setObjectName("AudioStage")
        self.audio_frame.setMinimumHeight(180)
        af_lay = QVBoxLayout(self.audio_frame)
        af_lay.setContentsMargins(24, 24, 24, 24)
        af_lay.setSpacing(12)
        af_lay.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.player_big_art = QLabel()
        self.player_big_art.setFixedSize(260, 260)
        self.player_big_art.setAlignment(Qt.AlignmentFlag.AlignCenter)
        af_lay.addWidget(self.player_big_art, alignment=Qt.AlignmentFlag.AlignCenter)

        self.player_audio_badge = QLabel("AUDIO NATIVO")
        self.player_audio_badge.setObjectName("CategoryPill")
        af_lay.addWidget(self.player_audio_badge, alignment=Qt.AlignmentFlag.AlignCenter)
        left.addWidget(self.audio_frame, 1)

        self.loading_stage = ModernVideoLoadingStage(self.palette, self)
        self.loading_stage.back_clicked.connect(self._go_back_from_player)
        self.loading_stage.hide()
        left.addWidget(self.loading_stage, 1)

        # Controles flotantes DENTRO del video estilo YouTube (auto-oculta tras 3s)
        self.video_overlay = VideoOverlayControls(
            self,
            self.palette,
            initial_volume=int(self.config.data.get("volume", 85)),
        )
        self.video_overlay.back_clicked.connect(self._go_back_from_player)
        self.video_overlay.play_toggle_clicked.connect(self.toggle_play_pause)
        self.video_overlay.user_activity.connect(self._on_overlay_user_activity)
        self.video_overlay.fullscreen_toggle_clicked.connect(self.toggle_player_fullscreen)
        self.video_overlay.quality_menu_requested.connect(self.open_quality_menu)
        self.video_overlay.pip_requested.connect(self.open_mini_player)
        self.video_overlay.hide()
        self.p_quality_btn = self.video_overlay.quality_btn
        self.p_pip_btn = self.video_overlay.pip_btn

        self.seek_slider = self.video_overlay.seek_slider
        self.seek_slider.seek_started.connect(self._on_seek_started)
        self.seek_slider.seek_preview.connect(self._on_seek_preview)
        self.seek_slider.seek_committed.connect(self._on_seek_committed)
        self.seek_slider.seek_cancelled.connect(lambda: setattr(self, "_seeking", False))
        self.time_cur_lbl = self.video_overlay.time_cur_lbl
        self.time_tot_lbl = self.video_overlay.time_tot_lbl

        self.p_shuffle_btn = self.video_overlay.shuffle_btn
        self.p_shuffle_btn.clicked.connect(self.toggle_shuffle)
        self.p_prev_btn = self.video_overlay.prev_btn
        self.p_prev_btn.clicked.connect(self.play_prev)
        self.p_play_btn = self.video_overlay.play_btn
        self.p_play_btn.clicked.connect(self.toggle_play_pause)
        self.p_next_btn = self.video_overlay.next_btn
        self.p_next_btn.clicked.connect(self.play_next)
        self.p_repeat_btn = self.video_overlay.repeat_btn
        self.p_repeat_btn.clicked.connect(self.toggle_repeat)
        self.btn_mute = self.video_overlay.mute_btn
        self.btn_mute.clicked.connect(self.toggle_mute)
        self.vol_slider = self.video_overlay.vol_slider
        self.vol_slider.valueChanged.connect(self._on_volume_changed)
        self.p_fs_btn = self.video_overlay.fs_btn
        self.p_fs_btn.clicked.connect(self.toggle_player_fullscreen)

        # Ficha estilo YouTube debajo del video: título, canal, avatar, suscribirse y descripción
        self.p_info_card = QFrame()
        self.p_info_card.setObjectName("VideoInfoCard")
        info_lay = QVBoxLayout(self.p_info_card)
        info_lay.setContentsMargins(18, 14, 18, 16)
        info_lay.setSpacing(12)

        self.p_title_lbl = QLabel("Selecciona un resultado")
        self.p_title_lbl.setObjectName("PlayerTitle")
        self.p_title_lbl.setWordWrap(True)
        info_lay.addWidget(self.p_title_lbl)

        channel_row = QHBoxLayout()
        channel_row.setSpacing(10)

        self.p_channel_avatar = QLabel()
        self.p_channel_avatar.setFixedSize(42, 42)
        self.p_channel_avatar.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.p_channel_avatar.setCursor(Qt.CursorShape.PointingHandCursor)
        self.p_channel_avatar.mouseReleaseEvent = lambda e: self.open_current_item_channel() if e.button() == Qt.MouseButton.LeftButton else None
        self.p_channel_avatar.setPixmap(make_initial_avatar("N", self.palette["primary"], 42))
        channel_row.addWidget(self.p_channel_avatar)

        ch_text_col = QVBoxLayout()
        ch_text_col.setSpacing(1)
        self.p_channel_name_lbl = QLabel("Canal")
        self.p_channel_name_lbl.setStyleSheet("font-size: 14px; font-weight: 700;")
        self.p_channel_name_lbl.setCursor(Qt.CursorShape.PointingHandCursor)
        self.p_channel_name_lbl.mouseReleaseEvent = lambda e: self.open_current_item_channel() if e.button() == Qt.MouseButton.LeftButton else None
        self.p_channel_subs_lbl = QLabel("")
        self.p_channel_subs_lbl.setObjectName("SubTitle")
        ch_text_col.addWidget(self.p_channel_name_lbl)
        ch_text_col.addWidget(self.p_channel_subs_lbl)
        channel_row.addLayout(ch_text_col)

        self.p_sub_btn = QPushButton("Suscribirse")
        self.p_sub_btn.setObjectName("ChannelSubBtn")
        self.p_sub_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.p_sub_btn.clicked.connect(self.toggle_current_channel_sub)
        self.p_sub_btn.hide()
        channel_row.addWidget(self.p_sub_btn)

        channel_row.addStretch(1)

        self.p_fav_btn = self._make_icon_btn("Guardar en Favoritos", self.toggle_current_favorite)
        self.p_jump_comments_btn = QPushButton("Comentarios")
        self.p_jump_comments_btn.setProperty("class", "OutlineBtn")
        self.p_jump_comments_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.p_jump_comments_btn.setToolTip("Ir directamente a los comentarios")
        self.p_jump_comments_btn.clicked.connect(lambda: self._scroll_player_info_to(self.p_comments_card))
        self.p_channel_btn = QPushButton("Ver canal")
        self.p_channel_btn.setProperty("class", "OutlineBtn")
        self.p_channel_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.p_channel_btn.setToolTip("Ver todos los videos de este canal")
        self.p_channel_btn.clicked.connect(self.open_current_item_channel)
        self.p_channel_btn.hide()
        self.p_dl_btn = QPushButton("  Descargar")
        self.p_dl_btn.setProperty("class", "TonalBtn")
        self.p_dl_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.p_dl_btn.clicked.connect(self.download_current_item)
        self.p_ext_btn = self._make_icon_btn("Abrir enlace original", self.open_current_external)

        channel_row.addWidget(self.p_fav_btn)
        channel_row.addWidget(self.p_jump_comments_btn)
        channel_row.addWidget(self.p_channel_btn)
        channel_row.addWidget(self.p_dl_btn)
        channel_row.addWidget(self.p_ext_btn)
        info_lay.addLayout(channel_row)

        self.p_desc_box = QFrame()
        self.p_desc_box.setObjectName("VideoDescBox")
        desc_lay = QVBoxLayout(self.p_desc_box)
        desc_lay.setContentsMargins(14, 11, 14, 11)
        desc_lay.setSpacing(6)

        self.p_meta_lbl = QLabel("Cliente nativo PyQt6 · 0% navegador · 0% anuncios")
        self.p_meta_lbl.setWordWrap(True)
        self.p_meta_lbl.setStyleSheet("font-size: 12px; font-weight: 700;")
        desc_lay.addWidget(self.p_meta_lbl)

        self.p_desc_lbl = QLabel("Selecciona un video o canción para ver su descripción.")
        self.p_desc_lbl.setTextFormat(Qt.TextFormat.RichText)
        self.p_desc_lbl.setOpenExternalLinks(False)
        self.p_desc_lbl.setWordWrap(True)
        self.p_desc_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextBrowserInteraction)
        self.p_desc_lbl.linkActivated.connect(self._on_rich_link_activated)
        self.p_desc_lbl.setStyleSheet("font-size: 12px;")
        desc_lay.addWidget(self.p_desc_lbl)

        self.p_desc_toggle_btn = QPushButton("Mostrar más")
        self.p_desc_toggle_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.p_desc_toggle_btn.setStyleSheet(
            "QPushButton { background: transparent; border: none; padding: 2px 0px; font-size: 12px; font-weight: 700; text-align: left; }"
        )
        self.p_desc_toggle_btn.clicked.connect(self.toggle_description_expand)
        self.p_desc_toggle_btn.hide()
        desc_lay.addWidget(self.p_desc_toggle_btn, alignment=Qt.AlignmentFlag.AlignLeft)

        info_lay.addWidget(self.p_desc_box)

        self.p_info_scroll = SmoothScrollArea()
        self.p_info_scroll.setWidgetResizable(True)
        self.p_info_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.p_info_scroll.verticalScrollBar().valueChanged.connect(lambda _v: self._schedule_lazy_thumbs(70))
        info_wrap = QWidget()
        info_wrap.setObjectName("PlayerInfoWrap")
        info_wrap_lay = QVBoxLayout(info_wrap)
        info_wrap_lay.setContentsMargins(0, 0, 6, 8)
        info_wrap_lay.setSpacing(0)
        info_wrap_lay.addWidget(self.p_info_card)
        info_wrap_lay.addSpacing(12)

        self.p_comments_card = QFrame()
        self.p_comments_card.setObjectName("VideoInfoCard")
        cm_lay = QVBoxLayout(self.p_comments_card)
        cm_lay.setContentsMargins(18, 14, 18, 16)
        cm_lay.setSpacing(10)

        cm_hdr = QHBoxLayout()
        cm_hdr.setSpacing(8)
        self.p_comments_title_lbl = QLabel("Comentarios")
        self.p_comments_title_lbl.setStyleSheet("font-size: 15px; font-weight: 700;")
        cm_hdr.addWidget(self.p_comments_title_lbl)
        self.p_comments_count_lbl = QLabel("0")
        self.p_comments_count_lbl.setObjectName("CategoryPill")
        cm_hdr.addWidget(self.p_comments_count_lbl)
        cm_hdr.addStretch(1)
        self.p_comments_top_btn = QPushButton("↑ Descripción")
        self.p_comments_top_btn.setProperty("class", "OutlineBtn")
        self.p_comments_top_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.p_comments_top_btn.clicked.connect(lambda: self._scroll_player_info_to(self.p_info_card))
        cm_hdr.addWidget(self.p_comments_top_btn)
        self.p_comments_reload_btn = QPushButton("Recargar")
        self.p_comments_reload_btn.setProperty("class", "OutlineBtn")
        self.p_comments_reload_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.p_comments_reload_btn.clicked.connect(
            lambda: self._start_comments_fetch(self.current_playing_item, force=True) if self.current_playing_item else None
        )
        cm_hdr.addWidget(self.p_comments_reload_btn)
        cm_lay.addLayout(cm_hdr)

        self.p_comments_status_lbl = QLabel("Selecciona un video para ver sus comentarios.")
        self.p_comments_status_lbl.setObjectName("SubTitle")
        self.p_comments_status_lbl.setWordWrap(True)
        cm_lay.addWidget(self.p_comments_status_lbl)

        self.p_comments_list_layout = QVBoxLayout()
        self.p_comments_list_layout.setContentsMargins(0, 0, 0, 0)
        self.p_comments_list_layout.setSpacing(4)
        cm_lay.addLayout(self.p_comments_list_layout)

        info_wrap_lay.addWidget(self.p_comments_card)
        info_wrap_lay.addStretch(1)
        self.p_info_scroll.setWidget(info_wrap)

        left.addWidget(self.p_info_scroll, 1)
        body.addWidget(self.player_left_container, 1)

        # Panel derecho: Cola "A continuación" y "Relacionados"
        self.queue_panel = QFrame()
        self.queue_panel.setObjectName("QueuePanel")
        self.queue_panel.setFixedWidth(350)
        qp_lay = QVBoxLayout(self.queue_panel)
        qp_lay.setContentsMargins(14, 14, 14, 14)
        qp_lay.setSpacing(10)

        qh = QHBoxLayout()
        q_icon = QLabel()
        self.queue_icon_lbl = q_icon
        qh.addWidget(q_icon)
        self.queue_panel_title = QLabel("A continuación")
        self.queue_panel_title.setStyleSheet("font-size: 15px; font-weight: 700;")
        qh.addWidget(self.queue_panel_title)
        qh.addStretch()
        self.queue_autoplay_btn = QPushButton("Radio ∞")
        self.queue_autoplay_btn.setProperty("class", "FilterChip")
        self.queue_autoplay_btn.setCheckable(True)
        self.queue_autoplay_btn.setChecked(self.autoplay_enabled)
        self.queue_autoplay_btn.setToolTip("Reproducción infinita inteligente basada en tu historial y el video actual")
        self.queue_autoplay_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.queue_autoplay_btn.setMinimumHeight(26)
        self.queue_autoplay_btn.setStyleSheet("padding: 0px 10px; font-size: 10px;")
        self.queue_autoplay_btn.toggled.connect(self._toggle_autoplay)
        qh.addWidget(self.queue_autoplay_btn)
        self.queue_count_lbl = QLabel("0")
        self.queue_count_lbl.setObjectName("CategoryPill")
        qh.addWidget(self.queue_count_lbl)
        qp_lay.addLayout(qh)

        seg_track = QFrame()
        seg_track.setObjectName("SegmentedTrack")
        seg_track.setFrameShape(QFrame.Shape.NoFrame)
        seg_track.setLineWidth(0)
        seg_track.setFixedHeight(40)
        tabs_row = QHBoxLayout(seg_track)
        tabs_row.setContentsMargins(4, 4, 4, 4)
        tabs_row.setSpacing(4)
        self.tab_queue_btn = QPushButton("Cola")
        self.tab_queue_btn.setProperty("class", "FilterChip")
        self.tab_queue_btn.setCheckable(True)
        self.tab_queue_btn.setChecked(True)
        self.tab_queue_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.tab_queue_btn.clicked.connect(lambda: self._set_right_panel_mode("queue"))

        self.tab_related_btn = QPushButton("Relacionados")
        self.tab_related_btn.setProperty("class", "FilterChip")
        self.tab_related_btn.setCheckable(True)
        self.tab_related_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.tab_related_btn.clicked.connect(lambda: self._set_right_panel_mode("related"))

        tab_group = QButtonGroup(self)
        tab_group.addButton(self.tab_queue_btn)
        tab_group.addButton(self.tab_related_btn)
        tabs_row.addWidget(self.tab_queue_btn, 1)
        tabs_row.addWidget(self.tab_related_btn, 1)
        qp_lay.addWidget(seg_track)

        q_scroll = SmoothScrollArea()
        q_scroll.setWidgetResizable(True)
        self.queue_scroll = q_scroll
        q_scroll.verticalScrollBar().valueChanged.connect(lambda _v: self._schedule_lazy_thumbs(70))
        q_container = QWidget()
        q_container.setObjectName("QueueContainer")
        self.queue_list_layout = QVBoxLayout(q_container)
        self.queue_list_layout.setContentsMargins(0, 0, 0, 0)
        self.queue_list_layout.setSpacing(6)
        self.queue_list_layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        q_scroll.setWidget(q_container)
        qp_lay.addWidget(q_scroll, 1)

        body.addWidget(self.queue_panel)
        outer.addLayout(body, 1)
        return page

    def _make_icon_btn(self, tooltip: str, slot) -> QToolButton:
        btn = QToolButton()
        btn.setProperty("class", "IconBtn")
        btn.setToolTip(tooltip)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.clicked.connect(slot)
        return btn

    def _build_shortcuts(self):
        QShortcut(QKeySequence("Ctrl+L"), self, self.search_input.setFocus)
        QShortcut(QKeySequence("Ctrl+D"), self, self.toggle_theme)
        QShortcut(QKeySequence("Space"), self, self._space_toggle_play)
        QShortcut(QKeySequence("Ctrl+J"), self, self.open_json_inspector)
        QShortcut(QKeySequence("F11"), self, self.toggle_player_fullscreen)
        QShortcut(QKeySequence("Escape"), self, self._exit_fullscreen_if_active)

    def _space_toggle_play(self):
        if self.search_input.hasFocus():
            return
        self.toggle_play_pause()

    def _exit_fullscreen_if_active(self):
        if self._player_fullscreen:
            self.toggle_player_fullscreen()

    def _rebuild_rail(self):
        self._rail_divider = None
        while self.rail_items_layout.count():
            item = self.rail_items_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        self.rail_buttons.clear()
        self.rail_items_layout.setSpacing(8)

        sources_btn = NavRailButton("Redes", "menu")
        sources_btn.setToolTip("Abrir plataformas y redes")
        sources_btn.clicked.connect(self.open_sources_menu)
        self.rail_items_layout.addWidget(sources_btn)
        self.rail_buttons["__sources__"] = sources_btn

        div = QFrame()
        div.setFixedSize(34, 1)
        div.setStyleSheet(f"background-color: {self.palette['outline_variant']}; border: none;")
        self.rail_items_layout.addWidget(div, alignment=Qt.AlignmentFlag.AlignCenter)
        self._rail_divider = div

        for key, label, icon in (
            ("downloads", "Descargas", "download"),
            ("favorites", "Favoritos", "heart"),
            ("history", "Historial", "history"),
            ("deps", "Depend.", "layers"),
            ("__player__", "Reprod.", "play_circle"),
        ):
            btn = NavRailButton(label, icon)
            if key == "deps":
                btn.setToolTip("Instalar dependencias")
            if key == "__player__":
                btn.clicked.connect(self.show_player_page)
            else:
                btn.clicked.connect(lambda k=key: self._show_section(k))
            self.rail_items_layout.addWidget(btn)
            self.rail_buttons[key] = btn

        for b in self.rail_buttons.values():
            b.update_style(self.palette)
        self._update_rail_active()

    def open_sources_menu(self):
        menu = QMenu(self)
        menu.setObjectName("SourcesMenu")
        menu.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        menu.setWindowFlags(
            menu.windowFlags()
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.NoDropShadowWindowHint
        )
        menu.setMinimumWidth(220)

        active_on_feed = self.main_stack.currentWidget() == self.feed_page
        for src in self.config.all_sources:
            sid = str(src.get("id") or "")
            label = str(src.get("full_name") or src.get("name") or sid)
            if active_on_feed and sid == self.active_section:
                label = f"{label}  ✓"
            pcolor = str(src.get("color") or self.palette["primary"])
            icon_name = str(src.get("icon") or "globe")
            act_icon = QIcon(make_badge_pixmap(icon_name, pcolor, "#FFFFFF", 24, 8))
            menu.addAction(act_icon, label, lambda checked=False, s_id=sid: self._show_section(s_id))

        menu.addSeparator()
        add_icon = make_icon("add", self.palette["primary"], 18)
        menu.addAction(add_icon, "Añadir fuente JSON", lambda checked=False: self.open_add_source_dialog())

        anchor = self.rail_buttons.get("__sources__")
        if anchor is not None:
            pos = anchor.mapToGlobal(QPoint(anchor.width() + 8, 0))
            menu.exec(pos)
        else:
            menu.exec(self.mapToGlobal(QPoint(86, 80)))

    def _update_rail_active(self):
        cur = self.main_stack.currentWidget()
        source_ids = {str(s.get("id") or "") for s in self.config.all_sources}
        if cur == self.player_page:
            active_key = "__player__"
        elif cur == self.home_page:
            active_key = "home"
        elif hasattr(self, "deps_page") and cur == self.deps_page:
            active_key = "deps"
        elif self.active_section in source_ids:
            active_key = "__sources__"
        else:
            active_key = self.active_section
        for key, btn in self.rail_buttons.items():
            btn.set_active(key == active_key)
        src_btn = self.rail_buttons.get("__sources__")
        if src_btn is not None:
            if self.active_section in source_ids:
                active_src = self._find_source(self.active_section)
                src_btn.setToolTip(f"Redes · {active_src.get('full_name', '')}")
            else:
                src_btn.setToolTip("Abrir plataformas y redes")

    def _rebuild_source_combo(self):
        prev = self.source_combo.currentData()
        self.source_combo.clear()
        for src in self.config.all_sources:
            self.source_combo.addItem(src["full_name"], src["id"])
        idx = self.source_combo.findData(prev or self.active_section)
        if idx >= 0:
            self.source_combo.setCurrentIndex(idx)

    def _set_yt_filter(self, filter_mode: str):
        self._yt_filter = filter_mode if filter_mode in ("all", "videos", "playlists", "live") else "all"
        user_q = self.search_input.text().strip()
        if user_q:
            self.run_search()
            return
        self._rebuild_chips_row()
        self._load_platform_feed(self._find_source("youtube"), force=False)

    def _rebuild_chips_row(self):
        while self.chips_row.count():
            item = self.chips_row.takeAt(0)
            if item.widget():
                item.widget().deleteLater()

        if self.active_section == "downloads":
            for label, mode_key in (("Todo", "all"), ("Música", "music"), ("Videos", "video")):
                chip = QPushButton(label)
                chip.setProperty("class", "FilterChip")
                chip.setCheckable(True)
                chip.setChecked(self._downloads_filter == mode_key)
                chip.setCursor(Qt.CursorShape.PointingHandCursor)
                chip.clicked.connect(lambda _, m=mode_key: self._set_downloads_filter(m))
                self.chips_row.addWidget(chip)
            self.chips_row.addStretch()

            btn_music_dir = QPushButton("  Música/Niki")
            btn_music_dir.setProperty("class", "OutlineBtn")
            btn_music_dir.setIcon(make_icon("folder_open", self.palette["on_surface"], 15))
            btn_music_dir.setCursor(Qt.CursorShape.PointingHandCursor)
            btn_music_dir.clicked.connect(lambda: open_folder_select_file("", self.music_downloads_dir))
            self.chips_row.addWidget(btn_music_dir)

            btn_video_dir = QPushButton("  Videos/Niki")
            btn_video_dir.setProperty("class", "OutlineBtn")
            btn_video_dir.setIcon(make_icon("folder_open", self.palette["on_surface"], 15))
            btn_video_dir.setCursor(Qt.CursorShape.PointingHandCursor)
            btn_video_dir.clicked.connect(lambda: open_folder_select_file("", self.video_downloads_dir))
            self.chips_row.addWidget(btn_video_dir)
            return

        if self.active_section == "youtube" and not getattr(self, "_channel_mode_url", ""):
            yt_flt = getattr(self, "_yt_filter", "all")
            for label, f_key in (("Todo", "all"), ("Videos", "videos"), ("Playlists", "playlists"), ("En vivo", "live")):
                chip = QPushButton(label)
                chip.setProperty("class", "FilterChip")
                chip.setCheckable(True)
                chip.setChecked(yt_flt == f_key)
                chip.setCursor(Qt.CursorShape.PointingHandCursor)
                chip.clicked.connect(lambda _, k=f_key: self._set_yt_filter(k))
                self.chips_row.addWidget(chip)

            sep = QFrame()
            sep.setFixedSize(1, 20)
            sep.setStyleSheet(f"background-color: {self.palette['outline_variant']}; border: none;")
            self.chips_row.addWidget(sep)

        recent = self.library.data.get("recent_queries", [])
        max_recent = 4 if self.active_section == "youtube" else 6
        if recent:
            lbl = QLabel("Recientes:")
            lbl.setObjectName("StatusText")
            self.chips_row.addWidget(lbl)
            for q in recent[:max_recent]:
                chip = QPushButton(q if len(q) <= 22 else q[:19] + "…")
                chip.setProperty("class", "FilterChip")
                chip.setCursor(Qt.CursorShape.PointingHandCursor)
                chip.clicked.connect(lambda _, text=q: (self.search_input.setText(text), self.run_search()))
                self.chips_row.addWidget(chip)
        else:
            suggestions = ("en vivo", "rock español", "podcast tecnología") if self.active_section == "youtube" else ("lo-fi hip hop", "attack on titan cover", "rock español", "podcast tecnología")
            for s in suggestions:
                chip = QPushButton(s)
                chip.setProperty("class", "FilterChip")
                chip.setCursor(Qt.CursorShape.PointingHandCursor)
                chip.clicked.connect(lambda _, text=s: (self.search_input.setText(text), self.run_search()))
                self.chips_row.addWidget(chip)
        self.chips_row.addStretch()

    def _find_source(self, src_id: str) -> dict:
        sources = self.config.all_sources
        for s in sources:
            if s["id"] == src_id:
                return s
        return sources[0] if sources else DEFAULT_SOURCES[0]

    def apply_theme(self):
        theme = self.config.data["theme"]
        self.palette = get_palette(theme, self.config.data["accent"])
        self._current_scale = self._current_metrics().scale
        self.setStyleSheet(build_stylesheet(self.palette, self._current_scale))

        fg = self.palette["on_surface_variant"]
        self.brand_badge.setStyleSheet("QLabel { background: transparent; border: none; padding: 0px; }")
        self.brand_badge.setPixmap(load_niki_brand_logo(self.brand_badge.width() or 46, self.palette["primary"]))
        self.search_icon_lbl.setPixmap(render_svg_pixmap("search", fg, 20))
        self.btn_json.setIcon(make_icon("code", fg, 16))
        self.btn_open_downloads.setIcon(make_icon("folder_open", fg, 18))
        self.add_source_btn.setIcon(make_icon("add", self.palette["on_primary_container"], 17))
        self.btn_back_feed.setIcon(make_icon("arrow_back", fg, 16))
        self.channel_banner_title.setStyleSheet(
            f"font-size: 14px; font-weight: 700; color: {self.palette['on_surface']};"
        )
        if hasattr(self, "channel_hero"):
            self.channel_hero.update_theme(self.palette)
        self.rail_settings_btn.setIcon(make_icon("settings", fg, 20))
        self.rail_theme_btn.setIcon(make_icon("sun" if theme == "dark" else "moon", fg, 20))
        self.queue_icon_lbl.setPixmap(render_svg_pixmap("queue", self.palette["primary"], 18))

        self.video_overlay.update_theme(self.palette)
        ov_fg = "#FFFFFF"
        self.p_prev_btn.setIcon(make_icon("skip_prev", ov_fg, 20))
        self.p_next_btn.setIcon(make_icon("skip_next", ov_fg, 20))
        self.mini_prev_btn.setIcon(make_icon("skip_prev", fg, 20))
        self.mini_next_btn.setIcon(make_icon("skip_next", fg, 20))
        self.p_dl_btn.setIcon(make_icon("download", self.palette["on_primary_container"], 16))
        self.p_ext_btn.setIcon(make_icon("open_external", fg, 18))
        self.p_quality_btn.setIcon(make_icon("settings", ov_fg, 19))
        if hasattr(self, "p_pip_btn"):
            self.p_pip_btn.setIcon(make_icon("pip", ov_fg, 18))
        self.p_fs_btn.setIcon(make_icon("fullscreen_exit" if self._player_fullscreen else "fullscreen", ov_fg, 20))
        self.p_shuffle_btn.setIcon(make_icon("shuffle", self.palette["primary"] if self.shuffle_enabled else ov_fg, 18))
        self.p_repeat_btn.setIcon(make_icon("repeat", self.palette["primary"] if self.repeat_enabled else ov_fg, 18))
        self.p_channel_name_lbl.setStyleSheet(f"font-size: 14px; font-weight: 700; color: {self.palette['on_surface']};")
        self.p_meta_lbl.setStyleSheet(f"font-size: 12px; font-weight: 700; color: {self.palette['on_surface']};")
        self.p_desc_lbl.setStyleSheet(f"font-size: 12px; color: {self.palette['on_surface_variant']};")
        self.p_desc_toggle_btn.setStyleSheet(
            f"QPushButton {{ background: transparent; border: none; padding: 2px 0px; font-size: 12px; font-weight: 700; color: {self.palette['on_surface']}; text-align: left; }}"
        )
        if hasattr(self, "p_comments_title_lbl"):
            self.p_comments_title_lbl.setStyleSheet(
                f"font-size: 15px; font-weight: 700; color: {self.palette['on_surface']};"
            )
        for ccard in self._comment_cards:
            ccard.update_theme(self.palette)
        if hasattr(self, "p_desc_lbl"):
            self._set_video_description(self._current_full_description)

        self._update_play_icons()
        self._update_mute_icon()
        self._update_player_fav_icon()

        if not self.current_playing_item:
            self.mini_thumb.setPixmap(make_badge_pixmap("music_note", self.palette["surface_container_high"], fg, 48, 12))
            self.player_big_art.setPixmap(make_badge_pixmap("music_note", self.palette["surface_container_high"], self.palette["primary"], 220, 32))

        for btn in self.rail_buttons.values():
            btn.update_style(self.palette)
        if getattr(self, "_rail_divider", None) is not None:
            self._rail_divider.setStyleSheet(f"background-color: {self.palette['outline_variant']}; border: none;")
        for card in self.current_cards:
            card.update_theme(self.palette)
        for dcard in self.download_cards:
            dcard.update_theme(self.palette)
        for fcard in self._floating_dl_cards:
            fcard.update_theme(self.palette)
        for toast in self._active_toasts:
            toast.update_theme(self.palette)
        for dep_card in getattr(self, "_dep_cards", {}).values():
            dep_card.update_theme(self.palette)
        if hasattr(self, "deps_install_all_btn"):
            self.deps_install_all_btn.setIcon(make_icon("download", self.palette["on_primary"], 16))
        if hasattr(self, "deps_open_dir_btn"):
            self.deps_open_dir_btn.setIcon(make_icon("folder_open", self.palette["on_surface"], 16))
        if hasattr(self, "deps_summary_lbl"):
            self._refresh_deps_summary()
        if hasattr(self, "loading_stage"):
            self.loading_stage.update_theme(self.palette)
        if hasattr(self, "pip_window"):
            self.pip_window.update_theme(self.palette)
        self._update_home_theme()
        self._rebuild_queue_panel()

    def toggle_theme(self):
        self.config.data["theme"] = "light" if self.config.data["theme"] == "dark" else "dark"
        self.config.save()
        self.apply_theme()

    def set_theme(self, theme: str):
        self.config.data["theme"] = theme
        self.config.save()
        self.apply_theme()

    def set_accent(self, accent: str):
        self.config.data["accent"] = accent
        if accent == "blackpink":
            self.config.data["theme"] = "dark"
        self.config.save()
        self.apply_theme()

    def set_results_limit(self, limit: int):
        val = int(limit)
        self.config.data["results_per_search"] = 0 if val <= 0 else min(200, val)
        self.config.save()

    def _detach_qualities_worker(self):
        worker = self._qualities_worker
        if worker is None:
            return
        self._qualities_worker = None
        try:
            worker.qualities_ready.disconnect(self._on_qualities_ready)
        except Exception:
            pass
        if worker.isRunning():
            self._pending_qualities_workers.append(worker)
            worker.finished.connect(
                lambda w=worker: (
                    self._pending_qualities_workers.remove(w) if w in self._pending_qualities_workers else None,
                    w.deleteLater(),
                )
            )
        else:
            worker.deleteLater()

    def _start_qualities_fetch(self, item: dict):
        self._detach_qualities_worker()
        self._qualities_req_id += 1
        req_id = self._qualities_req_id
        self._available_qualities = []
        if str(item.get("local_path") or "").strip():
            return
        worker = StreamQualitiesThread(item, request_id=req_id, parent=self)
        worker.qualities_ready.connect(self._on_qualities_ready, Qt.ConnectionType.QueuedConnection)
        self._qualities_worker = worker
        worker.start()

    def _on_qualities_ready(self, req_id: int, options: list):
        if req_id != self._qualities_req_id:
            return
        self._available_qualities = list(options or [])

    def _default_quality_menu_options(self) -> list[dict]:
        return [
            {"key": "2160p60", "label": "2160p60", "badge": "4K", "height": 2160, "fps": 60},
            {"key": "2160p", "label": "2160p", "badge": "4K", "height": 2160, "fps": 30},
            {"key": "1440p60", "label": "1440p60", "badge": "2K", "height": 1440, "fps": 60},
            {"key": "1440p", "label": "1440p", "badge": "2K", "height": 1440, "fps": 30},
            {"key": "1080p60", "label": "1080p60", "badge": "HD", "height": 1080, "fps": 60},
            {"key": "1080p", "label": "1080p", "badge": "HD", "height": 1080, "fps": 30},
            {"key": "720p60", "label": "720p60", "badge": "HD", "height": 720, "fps": 60},
            {"key": "720p", "label": "720p", "badge": "HD", "height": 720, "fps": 30},
            {"key": "480p", "label": "480p", "badge": "", "height": 480, "fps": 30},
            {"key": "360p", "label": "360p", "badge": "", "height": 360, "fps": 30},
            {"key": "audio", "label": "Solo Audio", "badge": "HQ", "height": 0, "fps": 0},
        ]

    @staticmethod
    def _quality_height(q_key: str) -> int:
        low = str(q_key or "").strip().lower()
        if low == "audio":
            return 0
        m = re.search(r"(\d{3,4})", low)
        return int(m.group(1)) if m else 1080

    def _preferred_quality_mode(self) -> str:
        q = str(self.config.data.get("stream_quality", "1080p") or "1080p").strip().lower()
        return "1080p" if q == "auto" else q

    def _compute_pip_quality_cap(self) -> str:
        card_w = self.pip_window.active_global_geometry().width() if hasattr(self, "pip_window") else 384
        if LOW_END_PC:
            return "360p" if card_w <= 300 else "480p"
        return "720p"

    def _get_exact_playback_ms(self) -> int:
        live_ms = 0
        if isinstance(self.player, VlcMediaPlayer):
            live_ms = self.player.current_playback_ms()
        elif self.player is not None and hasattr(self.player, "position"):
            try:
                live_ms = int(self.player.position() or 0)
            except Exception:
                live_ms = 0
        slider_ms = max(0, int(self.seek_slider.value() or 0))
        return max(live_ms, slider_ms if live_ms <= 0 else live_ms, int(self._last_known_good_pos_ms or 0) if (live_ms <= 0 and slider_ms <= 0) else 0)

    def _schedule_pip_quality_policy(self, delay_ms: int = 750):
        if hasattr(self, "_pip_quality_timer"):
            self._pip_quality_timer.start(max(180, int(delay_ms)))

    def _evaluate_pip_quality_policy(self):
        item = self.current_playing_item
        if item is None:
            return
        if str(item.get("local_path") or "").strip():
            if hasattr(self, "pip_window"):
                self.pip_window.set_quality_badge("Local")
            return
        pref_q = self._preferred_quality_mode()
        if self.current_playing_kind != "video" or pref_q == "audio":
            if hasattr(self, "pip_window"):
                self.pip_window.set_quality_badge("Audio")
            return

        on_player = (self.main_stack.currentWidget() == self.player_page)
        pip_active = (
            hasattr(self, "pip_window")
            and (self.pip_window.isVisible() or self.pip_window.is_inline_video_active())
            and not self._pip_dismissed
        )
        if on_player or not pip_active:
            if self._active_quality_override:
                self._active_quality_override = ""
                if hasattr(self, "pip_window"):
                    self.pip_window.set_quality_badge("")
                self._switch_playback_quality(pref_q, is_override=True)
            return

        # En PCs normales solo bajamos si el video es realmente pesado (2K/4K >= 1440p)
        # para evitar cualquier recarga/corte al pasar de 720p/1080p a la tarjeta.
        pref_h = self._quality_height(pref_q)
        actual_h = self._quality_height(self._current_quality_label or pref_q)
        ref_h = max(pref_h, actual_h)
        min_trigger_h = 1080 if LOW_END_PC else 1440
        cap_q = self._compute_pip_quality_cap()
        cap_h = self._quality_height(cap_q)
        cur_q = self._effective_quality_mode()
        if ref_h >= min_trigger_h and ref_h > cap_h:
            if cur_q != cap_q:
                self._active_quality_override = cap_q
                self.pip_window.set_quality_badge(f"{cap_q.upper()} · Eco")
                self._switch_playback_quality(cap_q, is_override=True)
            else:
                self.pip_window.set_quality_badge(f"{cap_q.upper()} · Eco")
        else:
            if self._active_quality_override:
                self._active_quality_override = ""
                self._switch_playback_quality(pref_q, is_override=True)
            shown_q = (self._current_quality_label or pref_q).upper()
            self.pip_window.set_quality_badge(shown_q)

    def _switch_playback_quality(self, quality_key: str, is_override: bool = False):
        norm_q = "1080p" if quality_key in ("", "auto") else str(quality_key).strip().lower()
        if is_override:
            target_q = norm_q
        else:
            self._active_quality_override = ""
            self.config.data["stream_quality"] = norm_q
            self.config.save()
            idx = self.stream_quality_combo.findData(norm_q)
            if idx < 0:
                self.stream_quality_combo.blockSignals(True)
                self.stream_quality_combo.addItem(norm_q, norm_q)
                idx = self.stream_quality_combo.findData(norm_q)
                self.stream_quality_combo.blockSignals(False)
            if idx >= 0 and self.stream_quality_combo.currentIndex() != idx:
                self.stream_quality_combo.blockSignals(True)
                self.stream_quality_combo.setCurrentIndex(idx)
                self.stream_quality_combo.blockSignals(False)
            target_q = norm_q
            if hasattr(self, "pip_window"):
                self.pip_window.set_quality_badge(target_q.upper())
        if not self.current_playing_item:
            return
        resume_ms = self._get_exact_playback_ms()
        self.play_item(
            self.current_playing_item,
            from_list=False,
            preserve_position_ms=resume_ms,
            seamless_switch=True,
            override_quality=target_q if is_override else "",
        )

    def open_quality_menu(self):
        if not hasattr(self, "video_overlay"):
            return
        opts = self._available_qualities if self._available_qualities else self._default_quality_menu_options()
        current_q = self._effective_quality_mode()

        menu = QMenu(self.video_overlay)
        menu.setObjectName("QualityMenu")
        menu.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        menu.setWindowFlags(
            menu.windowFlags()
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.NoDropShadowWindowHint
        )
        menu.setMinimumWidth(196)

        for opt in opts:
            qkey = str(opt.get("key") or "").strip().lower()
            label = str(opt.get("label") or qkey)
            badge = str(opt.get("badge") or "").strip()
            text = f"{label}  ·  {badge}" if badge else label
            is_active = (qkey == current_q)
            if is_active:
                text = f"✓  {text}"
            else:
                text = f"     {text}"
            if qkey == "audio" and len(opts) > 1:
                menu.addSeparator()
            menu.addAction(
                text,
                lambda checked=False, k=qkey: QTimer.singleShot(
                    0, lambda q=k: self._switch_playback_quality(q)
                ),
            )

        self._quality_menu_open = True
        self._overlay_hide_timer.stop()
        try:
            menu.adjustSize()
            anchor = self.video_overlay.quality_btn
            btn_tl = anchor.mapToGlobal(QPoint(0, 0))
            hint = menu.sizeHint()
            x = btn_tl.x() + anchor.width() - hint.width()
            y = btn_tl.y() - hint.height() - 10
            screen = self.screen() or QApplication.primaryScreen()
            if screen is not None:
                avail = screen.availableGeometry()
                x = max(avail.left() + 8, min(x, avail.right() - hint.width() - 8))
                if y < avail.top() + 8:
                    y = btn_tl.y() + anchor.height() + 8
            menu.exec(QPoint(x, y))
        finally:
            self._quality_menu_open = False
            if self._active_media_stage() is self.video_frame:
                self._overlay_hide_timer.start()

    def set_stream_quality(self, quality: str):
        self._switch_playback_quality(quality)

    def _on_player_quality_changed(self):
        q = str(self.stream_quality_combo.currentData() or "1080p")
        self._switch_playback_quality(q)

    def _sync_inline_video_geometry(self):
        if self.video_widget is None or self._video_in_detached_pip:
            return
        cw = self.centralWidget()
        if cw is None:
            return
        on_player = self.main_stack.currentWidget() == self.player_page
        if on_player:
            if not self.video_frame.isVisible():
                self.video_widget.hide()
                return
            if self._player_fullscreen:
                target_geo = QRect(0, 0, cw.width(), cw.height())
                if self.video_widget.geometry() != target_geo:
                    self.video_widget.setGeometry(target_geo)
                if hasattr(self.video_widget, "set_fullscreen_mode") and not getattr(self.video_widget, "_fullscreen", False):
                    self.video_widget.set_fullscreen_mode(True)
            else:
                tl = self.video_frame.mapTo(cw, QPoint(0, 0))
                target_geo = QRect(tl, self.video_frame.size())
                if target_geo.width() > 4 and target_geo.height() > 4:
                    if hasattr(self.video_widget, "set_fullscreen_mode") and getattr(self.video_widget, "_fullscreen", False):
                        self.video_widget.set_fullscreen_mode(False)
                    if hasattr(self.video_widget, "set_corner_radius"):
                        self.video_widget.set_corner_radius(22.0)
                    if self.video_widget.geometry() != target_geo:
                        self.video_widget.setGeometry(target_geo)
            self.video_widget.raise_()
            if not self.video_widget.isVisible():
                self.video_widget.show()
        elif hasattr(self, "pip_window") and self.pip_window.is_inline_video_active():
            self.pip_window.sync_docked_anchor()
        else:
            self.video_widget.hide()

    def _attach_video_to_detached_pip(self):
        if self._video_in_detached_pip or self.video_widget is None or not hasattr(self, "pip_window"):
            return
        self._video_in_detached_pip = True
        self._video_in_pip = True
        self.pip_window.hide_docked_inline_video()
        if hasattr(self.video_widget, "set_fullscreen_mode"):
            self.video_widget.set_fullscreen_mode(True)
        self.pip_window.video_host_lay.addWidget(self.video_widget)
        self.video_widget.show()
        if isinstance(self.player, VlcMediaPlayer):
            QTimer.singleShot(0, self.player._attach_video_handle)
            QTimer.singleShot(80, self.player._attach_video_handle)

    def _attach_video_to_pip(self):
        if self._pip_mode == "detached":
            self._attach_video_to_detached_pip()
            return
        self._dock_video_back_to_central()
        if self.video_widget is not None and hasattr(self, "pip_window"):
            self._video_in_pip = True
            self.pip_window.show_docked_inline_video(self.video_widget)

    def _dock_video_back_to_central(self):
        if not self._video_in_detached_pip or self.video_widget is None or not hasattr(self, "pip_window"):
            return
        self._video_in_detached_pip = False
        self.pip_window.video_host_lay.removeWidget(self.video_widget)
        cw = self.centralWidget() or self
        self.video_widget.setParent(cw)
        if hasattr(self.video_widget, "set_fullscreen_mode"):
            self.video_widget.set_fullscreen_mode(self._player_fullscreen)
        self.video_widget.show()
        self.video_widget.raise_()
        if isinstance(self.player, VlcMediaPlayer):
            QTimer.singleShot(0, self.player._attach_video_handle)
            QTimer.singleShot(80, self.player._attach_video_handle)

    def _dock_video_back_to_player(self):
        self._video_in_pip = False
        if hasattr(self, "pip_window"):
            self.pip_window.hide_docked_inline_video()
        self._dock_video_back_to_central()
        self._sync_inline_video_geometry()

    def _on_pip_mode_toggle_requested(self, new_mode: str):
        mode = "detached" if str(new_mode).strip().lower() == "detached" else "docked"
        self._pip_mode = mode
        self.config.data["pip_mode"] = mode
        self.config.save()
        if hasattr(self, "pip_window"):
            if mode == "docked":
                self._dock_video_back_to_central()
                self.pip_window.set_docked(True)
            else:
                self.pip_window.hide_docked_inline_video()
                self.pip_window.set_docked(False)
            self._sync_pip_visibility()

    def _sync_pip_visibility(self):
        if not hasattr(self, "pip_window"):
            return
        self.mini_player_bar.hide()
        on_player = self.main_stack.currentWidget() == self.player_page
        is_minimized = bool(self.windowState() & Qt.WindowState.WindowMinimized)
        if on_player or not self.current_playing_item or self._pip_dismissed:
            self.pip_window.hide()
            self._dock_video_back_to_player()
            self._schedule_pip_quality_policy(220)
            return
        if self._pip_mode == "docked" and (is_minimized or not self.isVisible()):
            self.pip_window.hide_docked_inline_video()
            self.pip_window.hide()
            return
        want_docked = (self._pip_mode == "docked")
        is_video = (self.current_playing_kind == "video") and (self.video_widget is not None)
        if want_docked and is_video:
            self._dock_video_back_to_central()
            self.pip_window.set_docked(True)
            self._video_in_pip = True
            self.pip_window.show_docked_inline_video(self.video_widget)
            self._schedule_pip_quality_policy(750)
            return
        self.pip_window.hide_docked_inline_video()
        if self.pip_window.is_docked() != want_docked:
            self.pip_window.set_docked(want_docked)
        self.pip_window.set_video_mode(is_video)
        if is_video:
            self._attach_video_to_detached_pip()
        else:
            self._dock_video_back_to_central()
            if self.video_widget is not None:
                self.video_widget.hide()
        self.pip_window.show_pip()
        self._schedule_pip_quality_policy(750)

    def _on_pip_closed(self):
        self._pip_dismissed = True
        if self.player is not None and self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self.player.pause()
        self.pip_window.hide_docked_inline_video()
        self.pip_window.hide()
        self._dock_video_back_to_central()
        if self.video_widget is not None and self.main_stack.currentWidget() != self.player_page:
            self.video_widget.hide()

    def _run_deferred_home_refresh(self):
        if self._home_dirty and self.main_stack.currentWidget() == self.home_page:
            self._home_dirty = False
            self._refresh_home_dashboard()
            if self.video_widget is not None and self.pip_window.is_inline_video_active():
                self.video_widget.raise_()

    def show_home_page(self):
        if self._player_fullscreen:
            self.toggle_player_fullscreen()
        self._hide_video_overlay()
        self.top_bar.show()
        self.main_stack.setCurrentWidget(self.home_page)
        self._sync_pip_visibility()
        self._update_rail_active()
        self._reposition_floating_dl_cards(animate=True)
        if self._home_dirty:
            self._home_refresh_timer.start(45)
        self._schedule_lazy_thumbs(110)

    def open_mini_player(self):
        if not self.current_playing_item:
            return
        self._pip_dismissed = False
        if self._player_fullscreen:
            self.toggle_player_fullscreen()
        self._go_back_from_player()

    def _go_back_from_player(self):
        if self.active_section == "home":
            self.show_home_page()
        else:
            self.show_feed_page()

    def show_feed_page(self):
        if self._player_fullscreen:
            self.toggle_player_fullscreen()
        self._hide_video_overlay()
        self.top_bar.show()
        self.main_stack.setCurrentWidget(self.feed_page)
        self._sync_pip_visibility()
        self._update_rail_active()
        self._reposition_floating_dl_cards(animate=True)
        self._schedule_lazy_thumbs(110)

    def show_player_page(self):
        self._pip_dismissed = False
        self.top_bar.hide()
        self.player_header_widget.hide()
        self.main_stack.setCurrentWidget(self.player_page)
        self._sync_pip_visibility()
        self._update_rail_active()
        self._reposition_floating_dl_cards(animate=True)
        if not self._overlay_poll_timer.isActive():
            self._overlay_poll_timer.start()
        QTimer.singleShot(0, lambda: (self._update_video_stage_height(), self._sync_inline_video_geometry()))
        QTimer.singleShot(20, lambda: (self._sync_inline_video_geometry(), self._sync_video_overlay(force_show_controls=True)))
        self._schedule_lazy_thumbs(120)

    @staticmethod
    def _item_dedup_key(item: dict) -> str:
        return f"{item.get('platform', '')}:{item.get('id', '')}:{item.get('url', '')}".lower()

    def _resolve_page_limit(self) -> int:
        val = int(self.config.data.get("results_per_search", 0) or 0)
        return 60 if val <= 0 else max(10, min(200, val))

    def _update_channel_banner(self):
        if self._channel_mode_url:
            is_pl = "/playlist" in self._channel_mode_url.lower()
            if not is_pl and hasattr(self, "channel_hero"):
                self.feed_header_widget.hide()
                self.chips_row_widget.hide()
                self.channel_banner.hide()
                self.channel_hero.adapt_width(self.width())
                self.channel_hero.set_videos_count(len(self.current_items), has_more=self._has_more)
                self.channel_hero.set_subscribed(self.library.is_subscribed(self._channel_mode_url))
                self.channel_hero.show()
                return
            if hasattr(self, "feed_header_widget"):
                self.feed_header_widget.show()
            if hasattr(self, "chips_row_widget"):
                self.chips_row_widget.show()
            if hasattr(self, "channel_hero"):
                self.channel_hero.hide()
            name = self._channel_mode_name or "Playlist"
            self.channel_banner_title.setText(f"Playlist: {name}")
            self.channel_banner_sub.setText(
                f"{len(self.current_items)} videos en esta playlist · Desplázate abajo para cargar más"
                if self._has_more
                else f"{len(self.current_items)} videos en esta playlist"
            )
            self.open_channel_btn.hide()
            self.channel_banner.show()
            return
        if hasattr(self, "feed_header_widget"):
            self.feed_header_widget.show()
        if hasattr(self, "chips_row_widget"):
            self.chips_row_widget.show()
        if hasattr(self, "channel_hero"):
            self.channel_hero.hide()
        if self._matched_channel and self._matched_channel.get("url"):
            ch_name = self._matched_channel.get("name") or "Canal detectado"
            self.channel_banner_title.setText(f"Canal detectado: {ch_name}")
            self.channel_banner_sub.setText("Abre el catálogo completo de videos de este canal (100+ videos)")
            self.open_channel_btn.show()
            self.channel_banner.show()
            return
        self.channel_banner.hide()

    def _update_load_more_btn(self):
        if self.active_section in ("favorites", "history") or not self.current_items or not self._has_more:
            self.load_more_btn.hide()
            return
        self.load_more_btn.setEnabled(not self._is_loading_more)
        self.load_more_btn.setText("Cargando más videos..." if self._is_loading_more else "Cargar más resultados")
        self.load_more_btn.show()

    def _on_channel_banner_clicked(self):
        if self._matched_channel and self._matched_channel.get("url"):
            self.open_channel_catalog(
                str(self._matched_channel["url"]),
                str(self._matched_channel.get("name") or "Canal"),
            )

    def open_current_item_channel(self):
        if not self.current_playing_item:
            return
        ch_url = str(self.current_playing_item.get("channel_url") or "").strip()
        ch_name = str(self.current_playing_item.get("artist") or "Canal").strip()
        if ch_url:
            self.open_channel_catalog(ch_url, ch_name)

    def _set_downloads_filter(self, filter_mode: str):
        self._downloads_filter = filter_mode if filter_mode in ("all", "music", "video") else "all"
        self._show_section("downloads")

    def _scan_downloads(self) -> list[dict]:
        self.music_downloads_dir = get_music_downloads_dir()
        self.video_downloads_dir = get_video_downloads_dir()
        entries: list[tuple[float, dict]] = []
        scan_targets = [
            (self.music_downloads_dir, "music", _AUDIO_EXTS | {".webm"}),
            (self.video_downloads_dir, "video", _VIDEO_EXTS),
        ]
        for folder, folder_kind, allowed_exts in scan_targets:
            if self._downloads_filter in ("music", "video") and self._downloads_filter != folder_kind:
                continue
            if not folder.is_dir():
                continue
            try:
                files = list(folder.iterdir())
            except OSError:
                continue
            for p in files:
                if not p.is_file():
                    continue
                ext = p.suffix.lower()
                if ext in _PARTIAL_EXTS or ext not in allowed_exts:
                    continue
                try:
                    st = p.stat()
                    mtime = st.st_mtime
                    size_bytes = st.st_size
                except OSError:
                    continue
                meta = self.downloads_index.get(str(p)) or {}
                date_txt = datetime.datetime.fromtimestamp(mtime).strftime("%d/%m/%Y %H:%M")
                item = {
                    "id": hashlib.sha1(str(p.resolve()).encode("utf-8")).hexdigest()[:12],
                    "title": str(meta.get("title") or p.stem),
                    "artist": str(meta.get("artist") or ("Música local" if folder_kind == "music" else "Video local")),
                    "album": "",
                    "duration": int(meta.get("duration") or 0),
                    "duration_text": str(meta.get("duration_text") or ""),
                    "views": 0,
                    "views_text": "",
                    "url": str(meta.get("url") or QUrl.fromLocalFile(str(p.resolve())).toString()),
                    "local_path": str(p.resolve()),
                    "filename": p.name,
                    "file_ext": ext,
                    "size_bytes": size_bytes,
                    "size_text": _format_bytes_human(size_bytes).lstrip("~"),
                    "date_text": date_txt,
                    "thumbnail": str(meta.get("thumbnail") or ""),
                    "platform": str(meta.get("platform") or "local"),
                    "platform_name": str(meta.get("platform_name") or "Local"),
                    "platform_color": str(meta.get("platform_color") or ("#0B7A4B" if folder_kind == "music" else self.palette["primary"])),
                    "kind": folder_kind,
                    "stream_direct": "",
                    "download_query": "",
                    "downloadable": False,
                }
                entries.append((mtime, item))
        entries.sort(key=lambda pair: pair[0], reverse=True)
        return [it for _, it in entries]

    def _delete_downloaded_item(self, item: dict):
        fp = str(item.get("local_path") or "").strip()
        if not fp:
            return
        reply = QMessageBox.question(
            self,
            "Eliminar descarga — Niki",
            f"¿Eliminar este archivo del disco?\n\n{Path(fp).name}",
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        try:
            Path(fp).unlink(missing_ok=True)
            self.downloads_index.remove(fp)
        except Exception as exc:
            QMessageBox.warning(self, "Error al eliminar", f"No se pudo eliminar el archivo:\n{exc}")
            return
        if self.active_section == "downloads":
            self._show_section("downloads")

    def _on_feed_scroll(self, value: int):
        if self.main_stack.currentWidget() != self.feed_page:
            return
        self._schedule_lazy_thumbs(70)
        if self.active_section in ("favorites", "history", "downloads"):
            return
        if not self._has_more or self._is_loading_more:
            return
        bar = self.feed_scroll.verticalScrollBar()
        if bar.maximum() > 0 and (bar.maximum() - value) <= 240:
            self.load_more_results()

    def _build_deps_page(self) -> QWidget:
        scroll = SmoothScrollArea()
        scroll.setWidgetResizable(True)
        container = QWidget()
        container.setObjectName("HomeContainer")
        lay = QVBoxLayout(container)
        lay.setContentsMargins(24, 20, 24, 28)
        lay.setSpacing(14)

        hdr = QHBoxLayout()
        hdr.setSpacing(12)
        tcol = QVBoxLayout()
        tcol.setSpacing(3)
        title = QLabel("Instalar dependencias")
        title.setObjectName("SectionTitle")
        tcol.addWidget(title)
        sub = QLabel(
            f"Todo se instala y busca primero en la carpeta especializada de Niki: {_NIKI_BIN_DIR}. "
            "Niki recuerda en memoria lo instalado para no volver a descargar en cada ejecución."
        )
        sub.setObjectName("SubTitle")
        sub.setWordWrap(True)
        tcol.addWidget(sub)
        hdr.addLayout(tcol, 1)
        lay.addLayout(hdr)

        banner = QFrame()
        banner.setObjectName("InfoBanner")
        blay = QVBoxLayout(banner)
        blay.setContentsMargins(16, 12, 16, 12)
        blay.setSpacing(8)
        self.deps_summary_lbl = QLabel("Comprobando dependencias...")
        self.deps_summary_lbl.setWordWrap(True)
        self.deps_summary_lbl.setStyleSheet(f"color: {self.palette['on_primary_container']}; font-size: 12px; font-weight: 600;")
        blay.addWidget(self.deps_summary_lbl)

        self.deps_global_progress = QProgressBar()
        self.deps_global_progress.setObjectName("LoadProgress")
        self.deps_global_progress.setRange(0, 100)
        self.deps_global_progress.setValue(0)
        self.deps_global_progress.setTextVisible(False)
        self.deps_global_progress.hide()
        blay.addWidget(self.deps_global_progress)

        btns = QGridLayout()
        btns.setSpacing(8)
        self.deps_install_all_btn = QPushButton("  Instalar todo lo faltante")
        self.deps_install_all_btn.setProperty("class", "FilledBtn")
        self.deps_install_all_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.deps_install_all_btn.clicked.connect(lambda: self._start_deps_install("__all__", force=False))
        btns.addWidget(self.deps_install_all_btn, 0, 0)

        self.deps_repair_all_btn = QPushButton("Reinstalar / Reparar todo")
        self.deps_repair_all_btn.setProperty("class", "TonalBtn")
        self.deps_repair_all_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.deps_repair_all_btn.clicked.connect(lambda: self._start_deps_install("__all__", force=True))
        btns.addWidget(self.deps_repair_all_btn, 0, 1)

        self.deps_refresh_btn = QPushButton("Verificar estado")
        self.deps_refresh_btn.setProperty("class", "OutlineBtn")
        self.deps_refresh_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.deps_refresh_btn.clicked.connect(lambda: self._refresh_deps_page(fast=False))
        btns.addWidget(self.deps_refresh_btn, 1, 0)

        self.deps_open_dir_btn = QPushButton("  Abrir carpeta bin")
        self.deps_open_dir_btn.setProperty("class", "OutlineBtn")
        self.deps_open_dir_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.deps_open_dir_btn.clicked.connect(lambda: open_folder_select_file("", _NIKI_BIN_DIR))
        btns.addWidget(self.deps_open_dir_btn, 1, 1)
        blay.addLayout(btns)
        lay.addWidget(banner)

        self._dep_cards = {}
        for st in get_all_dependency_statuses(fast=True):
            card = DependencyCard(st, self.palette, container)
            card.action_requested.connect(self._start_deps_install)
            lay.addWidget(card)
            self._dep_cards[st["key"]] = card

        lay.addStretch(1)
        scroll.setWidget(container)
        self._refresh_deps_summary()
        return scroll

    def _refresh_deps_summary(self):
        if not hasattr(self, "deps_summary_lbl"):
            return
        statuses = get_all_dependency_statuses(fast=True)
        total = len(statuses)
        ready = sum(1 for s in statuses if s["installed"])
        in_niki = sum(1 for s in statuses if s["installed"] and s["in_niki_dir"])
        missing = [s["title"].split(" (")[0] for s in statuses if not s["installed"]]
        if not missing:
            self.deps_summary_lbl.setText(
                f"✓ Todo listo ({ready}/{total} componentes disponibles · {in_niki} en carpeta Niki). "
                "Guardado en memoria: no volverá a descargar nada al iniciar."
            )
            self.deps_install_all_btn.setText("  Todo instalado")
        else:
            self.deps_summary_lbl.setText(
                f"Estado: {ready}/{total} listos · Faltan: {', '.join(missing)}. "
                "Pulsa \"Instalar todo lo faltante\" para descargarlos una sola vez en bin\\."
            )
            self.deps_install_all_btn.setText(f"  Instalar faltantes ({len(missing)})")
        self.deps_summary_lbl.setStyleSheet(
            f"color: {self.palette['on_primary_container']}; font-size: 12px; font-weight: 600;"
        )

    def _refresh_deps_page(self, fast: bool = True):
        if not hasattr(self, "_dep_cards"):
            return
        statuses = get_all_dependency_statuses(fast=fast)
        for st in statuses:
            card = self._dep_cards.get(st["key"])
            if card is not None:
                card.apply_status(st)
        self._refresh_deps_summary()
        self._refresh_home_dashboard()

    def show_deps_page(self):
        self._hide_video_overlay()
        if self._player_fullscreen:
            self.toggle_player_fullscreen()
        self.top_bar.show()
        self.active_section = "deps"
        self.main_stack.setCurrentWidget(self.deps_page)
        self._sync_pip_visibility()
        self._refresh_deps_page(fast=True)
        self._update_rail_active()

    def _set_deps_controls_busy(self, busy: bool):
        for btn in (self.deps_install_all_btn, self.deps_repair_all_btn, self.deps_refresh_btn):
            btn.setEnabled(not busy)
        for card in self._dep_cards.values():
            card.set_busy(busy)
        self.deps_global_progress.setVisible(busy)
        if busy:
            self.deps_global_progress.setRange(0, 0)
        else:
            self.deps_global_progress.setRange(0, 100)
            self.deps_global_progress.setValue(0)

    def _start_deps_install(self, target_key: str, force: bool = False):
        if self._deps_worker is not None and self._deps_worker.isRunning():
            return
        self._set_deps_controls_busy(True)
        if target_key == "__all__":
            self.deps_summary_lbl.setText(
                "Instalando / reparando todas las dependencias en %APPDATA%\\niki\\bin\\..."
                if force
                else "Instalando dependencias faltantes en %APPDATA%\\niki\\bin\\..."
            )
        else:
            self.deps_summary_lbl.setText(f"Procesando {target_key} en %APPDATA%\\niki\\bin\\...")
        worker = DepsInstallThread(target_key=target_key, force=force, parent=self)
        worker.progress.connect(self._on_deps_progress)
        worker.item_finished.connect(self._on_deps_item_finished)
        worker.all_finished.connect(self._on_deps_all_finished)
        self._deps_worker = worker
        worker.start()

    def _on_deps_progress(self, key: str, pct: int, message: str):
        card = self._dep_cards.get(key)
        if card is not None:
            card.set_progress(pct, message)

    def _on_deps_item_finished(self, key: str, ok: bool, message: str):
        card = self._dep_cards.get(key)
        if card is not None:
            card.set_progress(100 if ok else 0, ("✓ " if ok else "✕ ") + message)
        if key == "ffmpeg" and ok:
            self._ffmpeg_dir = find_ffmpeg_dir(force_recheck=True)
        if key == "vlc" and ok:
            global _VLC_MODULE
            _VLC_MODULE = None
            sys.modules.pop("vlc", None)
            if isinstance(self.player, VlcMediaPlayer):
                self.player.reload_vlc()

    def _on_deps_all_finished(self, results: dict):
        self._set_deps_controls_busy(False)
        self._deps_worker = None
        self._refresh_deps_page(fast=True)
        failed = [k for k, (ok, _msg) in (results or {}).items() if not ok]
        if failed:
            names = ", ".join(failed)
            QMessageBox.warning(
                self,
                "Instalación parcial",
                f"Algunas dependencias presentaron error: {names}.\nRevisa el mensaje en cada tarjeta y tu conexión a internet.",
            )

    def _show_section(self, section_id: str):
        if section_id == "home":
            self.active_section = "home"
            self.show_home_page()
            return
        if section_id == "deps":
            self.show_deps_page()
            return
        self.active_section = section_id
        self.show_feed_page()
        self._rebuild_chips_row()

        if section_id == "downloads":
            items = self._scan_downloads()
            self._is_discover_feed = False
            self._loaded_feed_source_id = "downloads"
            self._has_more = False
            self._next_offset = 0
            self._matched_channel = None
            self._channel_mode_url = ""
            self._channel_mode_name = ""
            self._update_channel_banner()
            self._update_load_more_btn()
            self.title_lbl.setText("Descargas")
            self.subtitle_lbl.setText(
                f"{len(items)} archivo(s) en Música/Niki y Videos/Niki"
            )
            self.current_payload = parse_json_payload(items, query="descargas")
            self.current_items = items
            self._render_cards()
            return

        if section_id == "favorites":
            favs = self.library.data.get("favorites", [])
            self._is_discover_feed = False
            self._loaded_feed_source_id = "favorites"
            self._has_more = False
            self._next_offset = 0
            self._matched_channel = None
            self._channel_mode_url = ""
            self._channel_mode_name = ""
            self._update_channel_banner()
            self._update_load_more_btn()
            self.title_lbl.setText("Favoritos")
            self.subtitle_lbl.setText(f"{len(favs)} elementos guardados localmente en library.json")
            self.current_payload = parse_json_payload(favs, query="favoritos")
            self.current_items = favs
            self._render_cards()
            return

        if section_id == "history":
            hist = self.library.data.get("history", [])
            self._is_discover_feed = False
            self._loaded_feed_source_id = "history"
            self._has_more = False
            self._next_offset = 0
            self._matched_channel = None
            self._channel_mode_url = ""
            self._channel_mode_name = ""
            self._update_channel_banner()
            self._update_load_more_btn()
            self.title_lbl.setText("Historial reciente")
            self.subtitle_lbl.setText(f"{len(hist)} últimos reproducidos")
            self.current_payload = parse_json_payload(hist, query="historial")
            self.current_items = hist
            self._render_cards()
            return

        src = self._find_source(section_id)
        idx = self.source_combo.findData(section_id)
        if idx >= 0:
            self.source_combo.setCurrentIndex(idx)
        self.title_lbl.setText(src["full_name"])
        self.subtitle_lbl.setText(src.get("description") or "Búsqueda nativa JSON con miniaturas")

        q = self.search_input.text().strip()
        if q:
            self.run_search()
        else:
            self._load_platform_feed(src, force=False)

    def _discover_cache_key(self, source: dict) -> str:
        src_id = str(source.get("id") or "")
        engine = str(source.get("engine") or src_id).lower()
        if engine == "youtube":
            return f"{src_id}|{getattr(self, '_yt_filter', 'all')}"
        return src_id

    def _pick_discover_query(self, source: dict) -> str:
        src_id = str(source.get("id") or "")
        engine = str(source.get("engine") or src_id).lower()
        if engine == "youtube":
            flt = str(getattr(self, "_yt_filter", "all") or "all").lower()
            if flt == "live":
                return "en vivo"
            if flt == "playlists":
                return "playlist exitos"
        if engine == "custom_json":
            endpoint = str(source.get("endpoint") or "").strip()
            return "" if endpoint and not endpoint.startswith(("http://", "https://")) else "music"
        pool = PLATFORM_DISCOVER_QUERIES.get(engine) or PLATFORM_DISCOVER_QUERIES.get(src_id.lower())
        if not pool:
            return "musica" if source.get("category") == "Música" else "trending"
        return pool[self._session_seed % len(pool)]

    def _load_platform_feed(self, source: dict, force: bool = False):
        src_id = str(source.get("id") or "")
        cache_key = self._discover_cache_key(source)
        query = self._pick_discover_query(source)
        yt_flt = getattr(self, "_yt_filter", "all")

        self.active_section = src_id
        self._loaded_feed_source_id = src_id
        self._is_discover_feed = True
        self._current_query = query
        self._matched_channel = None
        self._channel_mode_url = ""
        self._channel_mode_name = ""
        self._is_loading_more = False
        self.channel_banner.hide()
        self.load_more_btn.hide()

        self._detach_search_worker()
        self._detach_channel_worker()
        self._search_request_id += 1
        req_id = self._search_request_id

        if not force and cache_key in self._discover_cache:
            payload = self._discover_cache[cache_key]
            items = list(payload.get("items") or [])
            if items:
                self.load_progress.hide()
                self.current_payload = payload
                self.current_items = items
                self._has_more = bool(payload.get("has_more", False))
                self._next_offset = int(payload.get("next_offset", len(items)))
                matched = payload.get("matched_channel")
                self._matched_channel = matched if isinstance(matched, dict) and matched.get("url") else None
                self.title_lbl.setText(source.get("full_name") or src_id)
                more_tag = " · más disponibles" if self._has_more else ""
                self.subtitle_lbl.setText(f"{len(items)} recomendados en {source.get('full_name') or src_id}{more_tag}")
                self._render_cards()
                self._update_channel_banner()
                self._update_load_more_btn()
                return

        self.current_items = []
        self.load_progress.show()
        self.empty_lbl.hide()
        self._show_skeleton_cards()
        self.title_lbl.setText(source.get("full_name") or src_id)
        self.subtitle_lbl.setText(f"Cargando contenido recomendado de {source.get('full_name') or src_id}...")
        worker = SearchThread(
            query,
            source,
            limit=self._resolve_page_limit(),
            use_cache=True,
            request_id=req_id,
            offset=0,
            append=False,
            yt_filter=yt_flt,
            parent=self,
        )
        worker.finished_search.connect(self._on_search_finished)
        self.search_worker = worker
        worker.start()

    def _retire_worker(self, worker, signal_obj, slot_fn, pending_list: list):
        if worker is None:
            return
        try:
            signal_obj.disconnect(slot_fn)
        except Exception:
            pass
        try:
            worker.requestInterruption()
        except Exception:
            pass
        if worker.isRunning():
            try:
                worker.setParent(None)
            except Exception:
                pass
            if worker not in pending_list:
                pending_list.append(worker)
            worker.finished.connect(
                lambda w=worker, lst=pending_list: (
                    lst.remove(w) if w in lst else None,
                    w.deleteLater(),
                )
            )
        else:
            worker.deleteLater()

    def _detach_search_worker(self):
        worker = self.search_worker
        self.search_worker = None
        if worker is not None:
            self._retire_worker(worker, worker.finished_search, self._on_search_finished, self._pending_search_workers)

    def _detach_channel_worker(self):
        worker = self.channel_worker
        self.channel_worker = None
        if worker is not None:
            self._retire_worker(worker, worker.finished_channel, self._on_search_finished, self._pending_channel_workers)

    def _detach_related_worker(self):
        worker = self.related_worker
        self.related_worker = None
        if worker is not None:
            self._retire_worker(worker, worker.related_ready, self._on_related_ready, self._pending_related_workers)

    def run_search(self):
        query = self.search_input.text().strip()
        if not query:
            return
        src_id = self.source_combo.currentData() or self._pick_source_id_for_kind("video")
        source = self._find_source(src_id)
        self.active_section = src_id
        self._loaded_feed_source_id = src_id
        self._is_discover_feed = False
        self._current_query = query
        self._has_more = False
        self._next_offset = 0
        self._matched_channel = None
        self._channel_mode_url = ""
        self._channel_mode_name = ""
        self._is_loading_more = False
        self._update_channel_banner()
        self.load_more_btn.hide()
        self.show_feed_page()
        self.library.add_recent_query(query)
        self._rebuild_chips_row()

        self._detach_search_worker()
        self._detach_channel_worker()
        self._search_request_id += 1
        req_id = self._search_request_id

        self.load_progress.show()
        self.empty_lbl.hide()
        self._show_skeleton_cards()
        self.title_lbl.setText(source["full_name"])
        self.subtitle_lbl.setText(f"Consultando JSON para «{query}»...")
        limit = self._resolve_page_limit()
        worker = SearchThread(
            query,
            source,
            limit=limit,
            use_cache=True,
            request_id=req_id,
            offset=0,
            append=False,
            yt_filter=getattr(self, "_yt_filter", "all"),
            parent=self,
        )
        worker.finished_search.connect(self._on_search_finished)
        self.search_worker = worker
        worker.start()

    def _show_skeleton_cards(self):
        self._card_batch_timer.stop()
        self._cards_render_queue.clear()
        while self.cards_grid.count():
            it = self.cards_grid.takeAt(0)
            w = it.widget()
            if w is not None:
                if isinstance(w, SkeletonCard):
                    w.stop_anim()
                w.hide()
                w.deleteLater()
        self.current_cards.clear()
        self.download_cards.clear()
        cols = self._calc_feed_cols()
        thumb_h = self._calc_card_thumb_height(cols)
        for i in range(cols * 2):
            sk = SkeletonCard(self.palette, thumb_height=thumb_h)
            self.cards_grid.addWidget(sk, i // cols, i % cols)

    def _detach_channel_hero_worker(self):
        worker = self._channel_hero_worker
        self._channel_hero_worker = None
        if worker is not None:
            self._retire_worker(
                worker,
                worker.profile_ready,
                self._on_channel_hero_profile_ready,
                self._pending_channel_hero_workers,
            )

    def _start_channel_hero_fetch(self, channel_url: str, force_refresh: bool = False):
        clean_url = str(channel_url or "").strip()
        if not clean_url or "youtube.com" not in clean_url.lower():
            return
        self._detach_channel_hero_worker()
        worker = ChannelHeroFetchThread(clean_url, force_refresh=force_refresh, parent=self)
        worker.profile_ready.connect(self._on_channel_hero_profile_ready, Qt.ConnectionType.QueuedConnection)
        self._channel_hero_worker = worker
        worker.start()

    def _detach_banner_hd_worker(self):
        worker = self._banner_hd_worker
        self._banner_hd_worker = None
        if worker is not None:
            self._retire_worker(
                worker,
                worker.banner_ready,
                self._on_banner_hd_ready,
                self._pending_banner_workers,
            )

    def _start_banner_hd_fetch(self, raw_url: str):
        clean = str(raw_url or "").strip()
        if not clean:
            return
        self._detach_banner_hd_worker()
        worker = BannerHiResThread(clean, parent=self)
        worker.banner_ready.connect(self._on_banner_hd_ready, Qt.ConnectionType.QueuedConnection)
        self._banner_hd_worker = worker
        worker.start()

    def _on_banner_hd_ready(self, raw_url: str, data: bytes):
        if not hasattr(self, "channel_hero") or not data:
            return
        if self.channel_hero.banner_url != raw_url:
            return
        pm = QPixmap()
        if pm.loadFromData(data) and not pm.isNull():
            self.channel_hero.set_banner_pixmap(pm)

    def _apply_channel_hero_profile(self, profile: dict):
        if not isinstance(profile, dict) or not hasattr(self, "channel_hero"):
            return
        prev_bn = str(self._channel_hero_profile.get("banner") or "").strip()
        self._channel_hero_profile.update({k: v for k, v in profile.items() if v})
        if self._channel_hero_profile.get("name"):
            self._channel_mode_name = str(self._channel_hero_profile["name"])
        av_url = str(self._channel_hero_profile.get("avatar") or "").strip()
        bn_url = str(self._channel_hero_profile.get("banner") or "").strip()
        av_pm = self.thumb_cache.request(av_url, 240, 240) if av_url else None
        keep_bn_pm = self.channel_hero.banner_view._pm if (bn_url and bn_url == prev_bn) else None
        ch_url = str(self._channel_hero_profile.get("url") or self._channel_mode_url or "").strip()
        self.channel_hero.set_profile(
            self._channel_hero_profile,
            videos_count=len(self.current_items),
            has_more=self._has_more,
            subscribed=self.library.is_subscribed(ch_url),
            avatar_pm=av_pm,
            banner_pm=keep_bn_pm,
        )
        if bn_url and keep_bn_pm is None:
            self._start_banner_hd_fetch(bn_url)

    def _on_channel_hero_profile_ready(self, channel_url: str, profile: dict):
        if not self._channel_mode_url or "/playlist" in self._channel_mode_url.lower():
            return
        if channel_url.rstrip("/").lower() != self._channel_mode_url.rstrip("/").lower():
            return
        self._apply_channel_hero_profile(profile)
        name_key = str(profile.get("name") or self._channel_mode_name or "").strip().lower()
        if name_key:
            self.library.update_artist_profile(name_key, profile)

    def _go_back_from_channel(self):
        self._detach_channel_hero_worker()
        self._channel_mode_url = ""
        self._channel_mode_name = ""
        self._update_channel_banner()
        self.show_home_page()

    def _toggle_channel_hero_sub(self):
        ch_url = str(self._channel_hero_profile.get("url") or self._channel_mode_url or "").strip()
        if not ch_url:
            return
        prof = dict(self._channel_hero_profile)
        prof.setdefault("url", ch_url)
        prof.setdefault("name", self._channel_mode_name or "Canal")
        is_sub = self.library.toggle_subscription(prof)
        self.channel_hero.set_subscribed(is_sub)
        if hasattr(self, "p_sub_btn") and str((self._current_channel_profile or {}).get("url") or "").strip().rstrip("/").lower() == ch_url.rstrip("/").lower():
            self._update_channel_sub_btn(ch_url)

    def _open_channel_hero_external(self):
        ch_url = str(self._channel_hero_profile.get("url") or self._channel_mode_url or "").strip()
        if ch_url:
            QDesktopServices.openUrl(QUrl(ch_url))

    def open_channel_catalog(self, channel_url: str, channel_name: str = "Canal"):
        clean_url = str(channel_url or "").strip()
        if not clean_url:
            return
        self._channel_mode_url = clean_url
        self._channel_mode_name = channel_name or "Canal"
        self._has_more = False
        self._next_offset = 0
        self._is_loading_more = False
        self.active_section = "youtube"
        self.current_items = []
        self.load_more_btn.hide()
        self.show_feed_page()

        # Precargar inmediatamente avatar/banner si ya existen en caché o perfil actual
        seed_prof: dict = {"name": self._channel_mode_name, "url": clean_url}
        for cand in (
            self._current_channel_profile if isinstance(self._current_channel_profile, dict) else {},
            self._home_profiles_cache.get(self._channel_mode_name.strip().lower(), {}),
            self._matched_channel if isinstance(self._matched_channel, dict) else {},
        ):
            c_url = str(cand.get("url") or cand.get("channel_url") or "").strip().rstrip("/").lower()
            if c_url and c_url == clean_url.rstrip("/").lower():
                for k in ("id", "name", "handle", "avatar", "banner", "subscribers_text", "description"):
                    if cand.get(k) and not seed_prof.get(k):
                        seed_prof[k] = cand[k]
        self._channel_hero_profile = seed_prof
        if "/playlist" not in clean_url.lower():
            self._apply_channel_hero_profile(seed_prof)
            if not seed_prof.get("banner") or not seed_prof.get("avatar"):
                self._start_channel_hero_fetch(clean_url, force_refresh=False)

        self._detach_search_worker()
        self._detach_channel_worker()
        self._search_request_id += 1
        req_id = self._search_request_id

        self.load_progress.show()
        self.empty_lbl.hide()
        self._show_skeleton_cards()
        self.title_lbl.setText(self._channel_mode_name)
        self.subtitle_lbl.setText(f"Cargando catálogo completo de «{self._channel_mode_name}»...")
        self._update_channel_banner()
        is_music = "music.youtube.com" in clean_url.lower()
        worker = ChannelVideosThread(
            clean_url,
            limit=self._resolve_page_limit(),
            offset=0,
            is_music=is_music,
            request_id=req_id,
            append=False,
            parent=self,
        )
        worker.finished_channel.connect(self._on_search_finished)
        self.channel_worker = worker
        worker.start()

    def load_more_results(self):
        if not self._has_more or self._is_loading_more:
            return
        if self.active_section in ("favorites", "history"):
            return

        self._is_loading_more = True
        self._update_load_more_btn()
        self.load_progress.show()
        req_id = self._search_request_id
        limit = self._resolve_page_limit()

        if self._channel_mode_url:
            self._detach_channel_worker()
            is_music = "music.youtube.com" in self._channel_mode_url.lower()
            worker = ChannelVideosThread(
                self._channel_mode_url,
                limit=limit,
                offset=self._next_offset,
                is_music=is_music,
                request_id=req_id,
                append=True,
                parent=self,
            )
            worker.finished_channel.connect(self._on_search_finished)
            self.channel_worker = worker
            worker.start()
            return

        if not self._current_query:
            self._is_loading_more = False
            self.load_progress.hide()
            self._update_load_more_btn()
            return

        src_id = self.source_combo.currentData() or self.active_section or self._pick_source_id_for_kind("video")
        source = self._find_source(src_id)
        self._detach_search_worker()
        worker = SearchThread(
            self._current_query,
            source,
            limit=limit,
            use_cache=True,
            request_id=req_id,
            offset=self._next_offset,
            append=True,
            yt_filter=getattr(self, "_yt_filter", "all"),
            parent=self,
        )
        worker.finished_search.connect(self._on_search_finished)
        self.search_worker = worker
        worker.start()

    def _on_search_finished(
        self,
        ok: bool,
        payload: dict,
        error_msg: str,
        request_id: int = -1,
        append: bool = False,
    ):
        if request_id >= 0 and request_id != self._search_request_id:
            return
        self.load_progress.hide()
        self._is_loading_more = False
        if not ok:
            if append:
                self.subtitle_lbl.setText(f"No se pudieron cargar más resultados: {error_msg[:90]}")
                self._update_load_more_btn()
            else:
                self._card_batch_timer.stop()
                self._cards_render_queue.clear()
                while self.cards_grid.count():
                    it = self.cards_grid.takeAt(0)
                    w = it.widget()
                    if w is not None:
                        if isinstance(w, SkeletonCard):
                            w.stop_anim()
                        w.hide()
                        w.deleteLater()
                self.current_cards.clear()
                self.download_cards.clear()
                self.subtitle_lbl.setText(f"Error en búsqueda: {error_msg[:120]}")
                self.empty_lbl.setText(f"No se pudieron obtener resultados.\n{error_msg}")
                self.empty_lbl.show()
                self.load_more_btn.hide()
            return

        new_items = list(payload.get("items") or [])
        self._has_more = bool(payload.get("has_more", False))
        self._next_offset = int(payload.get("next_offset", self._next_offset + len(new_items)))
        matched = payload.get("matched_channel")
        if isinstance(matched, dict) and matched.get("url"):
            if self._channel_mode_url:
                self._channel_mode_name = matched.get("name") or self._channel_mode_name
                if "/playlist" not in self._channel_mode_url.lower() and hasattr(self, "channel_hero"):
                    self._apply_channel_hero_profile(matched)
                    if not self._channel_hero_profile.get("banner") or not self._channel_hero_profile.get("avatar"):
                        self._start_channel_hero_fetch(self._channel_mode_url, force_refresh=False)
            else:
                self._matched_channel = matched

        if append:
            existing_keys = {
                f"{it.get('platform', '')}:{it.get('id', '')}:{it.get('url', '')}".lower()
                for it in self.current_items
            }
            unique_new: list[dict] = []
            for it in new_items:
                key = f"{it.get('platform', '')}:{it.get('id', '')}:{it.get('url', '')}".lower()
                if key not in existing_keys:
                    existing_keys.add(key)
                    unique_new.append(it)
            start_idx = len(self.current_items)
            self.current_items.extend(unique_new)
            if self.current_payload is not None:
                self.current_payload["items"] = self.current_items
                self.current_payload["count"] = len(self.current_items)
                self.current_payload["has_more"] = self._has_more
                self.current_payload["next_offset"] = self._next_offset
            if unique_new:
                self._append_items_to_grid(start_idx, unique_new)
            if not new_items:
                self._has_more = False
        else:
            self.current_payload = payload
            self.current_items = new_items
            if self._is_discover_feed and new_items and not self._channel_mode_url:
                src_cur = self._find_source(self.active_section)
                self._discover_cache[self._discover_cache_key(src_cur)] = payload
                while len(self._discover_cache) > 4:
                    oldest_key = next(iter(self._discover_cache))
                    self._discover_cache.pop(oldest_key, None)
            self._render_cards()
            self._prefetch_items(self.current_items[:2])

        cache_tag = " · caché local" if payload.get("from_cache") else ""
        warns = payload.get("warnings") or []
        warn_tag = f" · avisos: {len(warns)}" if warns else ""
        more_tag = " · más disponibles" if self._has_more else ""
        label_name = self._channel_mode_name if self._channel_mode_url else payload.get("platform_name", "")
        if self._is_discover_feed and not self._channel_mode_url:
            self.subtitle_lbl.setText(
                f"{len(self.current_items)} recomendados en {label_name}{more_tag}{cache_tag}{warn_tag}"
            )
        else:
            self.subtitle_lbl.setText(
                f"{len(self.current_items)} resultados JSON ({label_name}){more_tag}{cache_tag}{warn_tag}"
            )
        self._update_channel_banner()
        self._update_load_more_btn()

    def _append_items_to_grid(self, start_idx: int, new_items: list[dict]):
        if not new_items:
            return
        self.empty_lbl.hide()
        cols = self._calc_feed_cols()
        if self._last_grid_cols != cols and self.current_cards:
            self._render_cards()
            return
        self._last_grid_cols = cols
        self._render_cols = cols
        for offset, it in enumerate(new_items):
            self._cards_render_queue.append((start_idx + offset, it))
        self._append_next_card_batch()
        if self._cards_render_queue:
            self._card_batch_timer.start()

    def _calc_card_thumb_height(self, cols: int) -> int:
        safe_cols = max(1, int(cols))
        avail_w = max(600, self.width() - 78 - 56 - 12 - (safe_cols - 1) * 14)
        card_w = avail_w / float(safe_cols)
        thumb_w = max(190.0, card_w - 28.0)
        return max(126, min(250, int(round(thumb_w * 9.0 / 16.0))))

    def _append_next_card_batch(self):
        if not self._cards_render_queue:
            self._card_batch_timer.stop()
            self._schedule_lazy_thumbs(60)
            return
        batch_sz = 6 if LOW_END_PC else 8
        batch = self._cards_render_queue[:batch_sz]
        del self._cards_render_queue[:batch_sz]
        cols = self._render_cols
        thumb_h = self._calc_card_thumb_height(cols)
        for i, media_item in batch:
            card = MediaCard(
                media_item,
                self.library.is_favorite(media_item),
                self.palette,
                thumb_height=thumb_h,
            )
            card.play_requested.connect(lambda it: self.play_item(it, from_list=True))
            card.download_requested.connect(self.open_download_dialog)
            card.favorite_requested.connect(self.toggle_favorite)
            card.playlist_open_requested.connect(self._on_open_playlist_card)
            self.cards_grid.addWidget(card, i // cols, i % cols)
            self.current_cards.append(card)
        self._schedule_lazy_thumbs(60)
        if not self._cards_render_queue:
            self._card_batch_timer.stop()

    def _render_cards(self):
        self._card_batch_timer.stop()
        self._cards_render_queue.clear()
        self._thumb_waiters.clear()
        while self.cards_grid.count():
            item = self.cards_grid.takeAt(0)
            w = item.widget()
            if w is not None:
                if isinstance(w, SkeletonCard):
                    w.stop_anim()
                w.hide()
                w.deleteLater()
        self.current_cards.clear()
        self.download_cards.clear()

        if not self.current_items:
            if self.active_section == "downloads":
                self.empty_lbl.setText(
                    "Todavía no hay archivos descargados en Música/Niki ni Videos/Niki.\n"
                    "Usa el botón de descarga en cualquier video o canción."
                )
            elif self.active_section == "favorites":
                self.empty_lbl.setText("Todavía no tienes favoritos.\nPulsa el corazón en cualquier tarjeta para guardarla.")
            elif self.active_section == "history":
                self.empty_lbl.setText("Tu historial está vacío.\nReproduce una canción o video para verlo aquí.")
            else:
                self.empty_lbl.setText(
                    "Escribe tu búsqueda arriba (YouTube, YT Music, Deezer, SoundCloud, iTunes)\n"
                    "o pega un enlace directo o @canal. Todo se carga en JSON nativo sin navegador."
                )
            self.empty_lbl.show()
            return

        self.empty_lbl.hide()
        cols = self._calc_feed_cols()
        self._last_grid_cols = cols
        self._render_cols = cols

        if self.active_section == "downloads":
            for i, dl_item in enumerate(self.current_items):
                dcard = DownloadCard(dl_item, self.palette)
                dcard.play_requested.connect(lambda it: self.play_item(it, from_list=True))
                dcard.open_requested.connect(open_file_in_os)
                dcard.folder_requested.connect(
                    lambda fp, it=dl_item: open_folder_select_file(
                        fp,
                        self.music_downloads_dir if it.get("kind") == "music" else self.video_downloads_dir,
                    )
                )
                dcard.delete_requested.connect(self._delete_downloaded_item)
                self.cards_grid.addWidget(dcard, i, 0, 1, cols)
                self.download_cards.append(dcard)
            self._schedule_lazy_thumbs(70)
            return

        self._cards_render_queue = list(enumerate(self.current_items))
        self._append_next_card_batch()
        if self._cards_render_queue:
            self._card_batch_timer.start()

    def _set_right_panel_mode(self, mode: str):
        self.right_panel_mode = "related" if mode == "related" else "queue"
        self.tab_queue_btn.setChecked(self.right_panel_mode == "queue")
        self.tab_related_btn.setChecked(self.right_panel_mode == "related")
        self.queue_panel_title.setText("Relacionados" if self.right_panel_mode == "related" else "A continuación")
        self._rebuild_queue_panel()

    def _fetch_related_for_item(self, item: dict):
        self._detach_related_worker()
        self._related_request_id += 1
        req_id = self._related_request_id
        self.related_items = []
        if self.right_panel_mode == "related":
            self._rebuild_queue_panel()
        worker = RelatedVideosThread(item, limit=24, request_id=req_id, parent=self)
        worker.related_ready.connect(self._on_related_ready)
        self.related_worker = worker
        worker.start()

    def _toggle_autoplay(self, checked: bool):
        self.autoplay_enabled = bool(checked)
        self.config.data["autoplay_enabled"] = self.autoplay_enabled
        self.config.save()
        if self.autoplay_enabled and self.current_playing_item is not None:
            self._ensure_endless_queue(force=False)

    def _remember_session_item(self, item: dict):
        if not isinstance(item, dict):
            return
        key = NikiRecommendEngine.item_key(item)
        sig = NikiRecommendEngine.normalize_sig(item)
        if key in self._session_played_keys:
            self._session_played_keys.remove(key)
        self._session_played_keys.append(key)
        if len(self._session_played_keys) > 160:
            del self._session_played_keys[:40]
        self._session_played_sigs.add(sig)
        if len(self._session_played_sigs) > 220:
            self._session_played_sigs = {NikiRecommendEngine.normalize_sig(it) for it in self.queue[max(0, self.queue_index - 12):self.queue_index + 1]}

    def _trim_queue_if_needed(self):
        max_len = 60 if LOW_END_PC else 90
        if len(self.queue) <= max_len:
            return
        keep_before = 12
        drop_count = max(0, self.queue_index - keep_before)
        if drop_count > 0:
            del self.queue[:drop_count]
            self.queue_index = max(0, self.queue_index - drop_count)

    def _current_taste_profile(self) -> dict:
        return NikiRecommendEngine.build_taste_profile(
            list(self.library.data.get("history", [])),
            list(self.library.data.get("favorites", [])),
            self.library.get_subscriptions(),
        )

    def _append_unique_to_queue(self, candidates: list[dict], limit: int = 16) -> int:
        if not candidates:
            return 0
        ex_keys = set(self._session_played_keys)
        ex_sigs = set(self._session_played_sigs)
        for q_it in self.queue:
            ex_keys.add(NikiRecommendEngine.item_key(q_it))
            ex_sigs.add(NikiRecommendEngine.normalize_sig(q_it))
        last_artist = ""
        if self.queue:
            last_artist = str(self.queue[-1].get("artist") or "")
        elif self.current_playing_item is not None:
            last_artist = str(self.current_playing_item.get("artist") or "")

        ranked = NikiRecommendEngine.rank_and_diversify(
            candidates,
            self._current_taste_profile(),
            seed_item=self.current_playing_item,
            exclude_keys=ex_keys,
            exclude_sigs=ex_sigs,
            limit=limit,
            last_artist=last_artist,
            rng=self._session_rng,
        )
        if not ranked:
            return 0
        self.queue.extend(ranked)
        self._trim_queue_if_needed()
        return len(ranked)

    def _detach_automix_worker(self):
        worker = self._automix_worker
        self._automix_worker = None
        if worker is not None:
            self._retire_worker(
                worker,
                worker.mix_ready,
                self._on_automix_ready,
                self._pending_automix_workers,
            )

    def _start_automix_radio(
        self,
        mode: str = "autoplay",
        seed_item: dict | None = None,
        artist_name: str = "",
        mode_label: str = "Radio infinita",
        play_immediately: bool = False,
    ):
        self._detach_automix_worker()
        self._automix_request_id += 1
        req_id = self._automix_request_id
        self._automix_in_flight = True
        self._current_mix_label = mode_label

        profile = self._current_taste_profile()
        queries = NikiRecommendEngine.build_remix_queries(
            profile,
            mode=mode,
            seed_item=seed_item,
            artist_name=artist_name,
            rng=self._session_rng,
        )
        ex_keys = set(self._session_played_keys)
        ex_sigs = set(self._session_played_sigs)
        if not play_immediately:
            for q_it in self.queue:
                ex_keys.add(NikiRecommendEngine.item_key(q_it))
                ex_sigs.add(NikiRecommendEngine.normalize_sig(q_it))

        last_artist = str((seed_item or self.current_playing_item or {}).get("artist") or "")
        if play_immediately:
            self.load_progress.show()
            if hasattr(self, "home_header") and self.main_stack.currentWidget() == self.home_page:
                self.home_header.meta_lbl.setText(f"Preparando {mode_label}...")
            else:
                self.p_meta_lbl.setText(f"Preparando {mode_label}...")

        worker = AutoMixRadioThread(
            seed_item=seed_item,
            queries=queries,
            sources=self.config.all_sources,
            profile=profile,
            exclude_keys=ex_keys,
            exclude_sigs=ex_sigs,
            mode=mode,
            mode_label=mode_label,
            last_artist=last_artist,
            limit=20,
            request_id=req_id,
            play_immediately=play_immediately,
            parent=self,
        )
        worker.mix_ready.connect(self._on_automix_ready, Qt.ConnectionType.QueuedConnection)
        self._automix_worker = worker
        worker.start()

    def _on_automix_ready(self, ok: bool, items: list, mode_label: str, request_id: int, play_immediately: bool):
        if request_id != self._automix_request_id:
            return
        self._automix_in_flight = False
        if play_immediately:
            self.load_progress.hide()

        if not ok or not items:
            if play_immediately:
                self.p_meta_lbl.setText("No se encontraron pistas para el remix; prueba de nuevo.")
                if hasattr(self, "home_header"):
                    self.home_header.refresh_clock()
            return

        if play_immediately:
            self._autoplay_consecutive_errors = 0
            self.queue = list(items)
            self.queue_index = 0
            self.play_item(items[0], from_list=False)
            self.p_meta_lbl.setText(f"{mode_label} · {len(items)} pistas listas")
        else:
            added = self._append_unique_to_queue(items, limit=16)
            if added > 0 and self.right_panel_mode == "queue":
                self._rebuild_queue_panel()
                self._prefetch_neighbors()

    def _ensure_endless_queue(self, force: bool = False):
        if not self.autoplay_enabled:
            return
        remaining = max(0, len(self.queue) - (self.queue_index + 1))
        if not force and remaining >= 4:
            return
        if self.related_items:
            added = self._append_unique_to_queue(self.related_items, limit=14)
            if added > 0:
                if self.right_panel_mode == "queue":
                    self._rebuild_queue_panel()
                    self._prefetch_neighbors()
                if max(0, len(self.queue) - (self.queue_index + 1)) >= 4 and not force:
                    return
        if not self._automix_in_flight:
            self._start_automix_radio(
                mode="autoplay",
                seed_item=self.current_playing_item,
                mode_label="Radio infinita",
                play_immediately=False,
            )

    def _on_related_ready(self, ok: bool, items: list, source_item: dict, request_id: int):
        if request_id != self._related_request_id:
            return
        if source_item != self.current_playing_item:
            return
        self.related_items = items if ok else []
        if self.autoplay_enabled:
            remaining = max(0, len(self.queue) - (self.queue_index + 1))
            if self.related_items and remaining < 6:
                added = self._append_unique_to_queue(self.related_items, limit=14)
                if added > 0 and self.right_panel_mode == "queue":
                    self._rebuild_queue_panel()
                    self._prefetch_neighbors()
                    return
            if max(0, len(self.queue) - (self.queue_index + 1)) < 3:
                self._ensure_endless_queue(force=False)
        if self.right_panel_mode == "related":
            self._rebuild_queue_panel()

    def _play_related_item(self, item: dict):
        rest = [x for x in self.related_items if x is not item]
        self.queue = [item] + rest
        self.queue_index = 0
        self.play_item(item, from_list=False)

    def _rebuild_queue_panel(self):
        while self.queue_list_layout.count():
            item = self.queue_list_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()
        self.queue_cards.clear()

        if self.right_panel_mode == "related":
            items_to_show = self.related_items
            self.queue_count_lbl.setText(str(len(items_to_show)))
            if not items_to_show:
                empty_txt = "Buscando videos relacionados..." if (self.related_worker and self.related_worker.isRunning()) else "Sin videos relacionados todavía."
                lbl = QLabel(empty_txt)
                lbl.setObjectName("CardDesc")
                lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
                lbl.setWordWrap(True)
                lbl.setStyleSheet("padding: 20px 10px;")
                self.queue_list_layout.addWidget(lbl)
                self.queue_list_layout.addStretch(1)
                return
            for q_item in items_to_show:
                qcard = QueueCard(q_item, False, self.palette)
                qcard.clicked.connect(self._play_related_item)
                self.queue_list_layout.addWidget(qcard, 0, Qt.AlignmentFlag.AlignTop)
                self.queue_cards.append(qcard)
            self.queue_list_layout.addStretch(1)
            self._schedule_lazy_thumbs(70)
            return

        self.queue_count_lbl.setText(str(len(self.queue)))
        for i, q_item in enumerate(self.queue):
            active = i == self.queue_index
            qcard = QueueCard(q_item, active, self.palette)
            qcard.clicked.connect(lambda it, idx=i: self._play_queue_index(idx))
            self.queue_list_layout.addWidget(qcard, 0, Qt.AlignmentFlag.AlignTop)
            self.queue_cards.append(qcard)
        self.queue_list_layout.addStretch(1)
        self._schedule_lazy_thumbs(70)

    @staticmethod
    def _is_widget_near_viewport(widget: QWidget | None, scroll: QScrollArea | None, margin: int = 300) -> bool:
        if widget is None or scroll is None:
            return False
        try:
            if not widget.isVisible():
                return False
            vp = scroll.viewport()
            if vp is None or vp.height() <= 0:
                return False
            top_y = widget.mapTo(vp, QPoint(0, 0)).y()
            bot_y = top_y + widget.height()
            return (bot_y >= -margin) and (top_y <= vp.height() + margin)
        except RuntimeError:
            return False

    def _schedule_lazy_thumbs(self, delay_ms: int = 90):
        if hasattr(self, "_lazy_thumb_timer"):
            self._lazy_thumb_timer.start(max(40, int(delay_ms)))

    def _lazy_request_for_widget(self, widget: object, url: str, target_w: int, target_h: int, max_budget: list[int]):
        clean_url = str(url or "").strip()
        if not clean_url or getattr(widget, "_thumb_requested_url", "") == clean_url:
            return
        if max_budget[0] <= 0:
            return
        setattr(widget, "_thumb_requested_url", clean_url)
        pm = self.thumb_cache.request(clean_url, target_w, target_h)
        if pm is not None:
            try:
                widget.set_thumbnail_pixmap(pm)
            except RuntimeError:
                pass
            return
        waiters = self._thumb_waiters.setdefault(clean_url, [])
        if widget not in waiters:
            waiters.append(widget)
        max_budget[0] -= 1

    def _load_visible_thumbs(self):
        if not hasattr(self, "main_stack"):
            return
        cur = self.main_stack.currentWidget()
        budget = [8 if LOW_END_PC else 14]
        margin = 220 if LOW_END_PC else 320

        if cur == self.home_page and hasattr(self, "home_scroll"):
            groups = (
                (self.home_badge_cards, 132, 132),
                (self.home_creator_tiles, 128, 128),
                (self.home_mini_cards, 320, 180),
                (self.home_history_rows, 172, 96),
                (self.home_sub_tiles, 112, 112),
            )
            for widgets, tw, th in groups:
                for w in widgets:
                    if budget[0] <= 0:
                        self._schedule_lazy_thumbs(180)
                        return
                    if self._is_widget_near_viewport(w, self.home_scroll, margin=margin):
                        self._lazy_request_for_widget(w, getattr(w, "thumb_url", ""), tw, th, budget)
        elif cur == self.feed_page and hasattr(self, "feed_scroll"):
            for w in self.current_cards:
                if budget[0] <= 0:
                    self._schedule_lazy_thumbs(160)
                    return
                if self._is_widget_near_viewport(w, self.feed_scroll, margin=margin):
                    self._lazy_request_for_widget(w, w.thumb_url, 360, 202, budget)
            for d in self.download_cards:
                if budget[0] <= 0:
                    self._schedule_lazy_thumbs(160)
                    return
                if self._is_widget_near_viewport(d, self.feed_scroll, margin=margin):
                    self._lazy_request_for_widget(d, d.thumb_url, 224, 126, budget)
        elif cur == self.player_page:
            q_scroll = getattr(self, "queue_scroll", None)
            if q_scroll is not None:
                for q in self.queue_cards:
                    if budget[0] <= 0:
                        self._schedule_lazy_thumbs(160)
                        return
                    if self._is_widget_near_viewport(q, q_scroll, margin=margin):
                        self._lazy_request_for_widget(q, q.thumb_url, 192, 108, budget)
            if hasattr(self, "p_info_scroll") and self._comment_cards:
                for c in self._comment_cards:
                    if budget[0] <= 0:
                        self._schedule_lazy_thumbs(180)
                        return
                    if self._is_widget_near_viewport(c, self.p_info_scroll, margin=margin):
                        self._lazy_request_for_widget(c, c.thumb_url, 72, 72, budget)

    def _on_thumbnail_ready(self, url: str, pixmap: QPixmap):
        if pixmap is None or pixmap.isNull():
            return
        waiters = self._thumb_waiters.pop(url, None)
        if waiters:
            for w in waiters:
                try:
                    w.set_thumbnail_pixmap(pixmap)
                except RuntimeError:
                    continue
        for fcard in self._floating_dl_cards:
            if fcard.thumb_url == url:
                fcard.set_thumbnail_pixmap(pixmap)
        if hasattr(self, "home_spotlight") and self.home_spotlight.thumb_url == url:
            self.home_spotlight.set_thumbnail_pixmap(pixmap)
        if hasattr(self, "home_top_artist_card") and self.home_top_artist_card.avatar_url == url:
            self.home_top_artist_card.set_avatar_pixmap(pixmap)
        if hasattr(self, "channel_hero") and self.channel_hero.avatar_url == url:
            self.channel_hero.set_avatar_pixmap(pixmap)
        if self._current_channel_avatar_url and url == self._current_channel_avatar_url:
            self.p_channel_avatar.setPixmap(round_pixmap(pixmap, 42, 42, 21))
        if self.current_playing_item and self.current_playing_item.get("thumbnail") == url:
            self.mini_thumb.setPixmap(round_pixmap(pixmap, 48, 48, 12))
            self.player_big_art.setPixmap(round_pixmap(pixmap, 256, 256, 28))
            self.loading_stage.set_thumbnail(pixmap)
            if hasattr(self, "pip_window"):
                self.pip_window.set_art_pixmap(pixmap)

    # ---- REPRODUCTOR NATIVO INTEGRADO ----

    def _play_queue_index(self, idx: int):
        if 0 <= idx < len(self.queue):
            self.queue_index = idx
            self.play_item(self.queue[idx], from_list=False)

    def _detach_resolve_worker(self):
        worker = self.resolve_worker
        self.resolve_worker = None
        if worker is not None:
            self._retire_worker(worker, worker.stream_ready, self._on_stream_ready, self._pending_resolve_workers)

    def _effective_quality_mode(self) -> str:
        if self._active_quality_override:
            return self._active_quality_override
        q = str(self.config.data.get("stream_quality", "1080p") or "1080p").strip().lower()
        return "1080p" if q == "auto" else q

    def _prefetch_items(self, items: list[dict]):
        if LOW_END_PC:
            return
        q_mode = self._effective_quality_mode()
        for it in items:
            if isinstance(it, dict):
                prefetch_stream(it, ffmpeg_dir=self._ffmpeg_dir, quality_mode=q_mode)

    def _prefetch_neighbors(self):
        if LOW_END_PC or not self.queue or len(self.queue) <= 1:
            return
        next_idx = (self.queue_index + 1) % len(self.queue)
        if next_idx != self.queue_index:
            self._prefetch_items([self.queue[next_idx]])

    def _on_open_playlist_card(self, item: dict):
        pl_url = str(item.get("url") or "").strip()
        pl_title = str(item.get("title") or "Playlist").strip()
        if pl_url:
            self.open_channel_catalog(pl_url, pl_title)

    def _play_playlist_item(self, item: dict):
        pl_url = str(item.get("url") or "").strip()
        if not pl_url:
            return
        self._play_request_id += 1
        req_id = self._play_request_id
        self.load_progress.show()
        self.subtitle_lbl.setText(f"Cargando playlist «{item.get('title') or 'Playlist'}»...")
        is_music = (item.get("kind") == "music") or ("music.youtube.com" in pl_url.lower())
        worker = ChannelVideosThread(
            pl_url,
            limit=60,
            offset=0,
            is_music=is_music,
            request_id=req_id,
            append=False,
            parent=self,
        )
        prev = getattr(self, "_playlist_play_worker", None)
        if prev is not None and prev.isRunning():
            try:
                prev.finished_channel.disconnect()
            except Exception:
                pass
            self._pending_channel_workers.append(prev)
            prev.finished.connect(
                lambda w=prev: (
                    self._pending_channel_workers.remove(w) if w in self._pending_channel_workers else None,
                    w.deleteLater(),
                )
            )
        self._playlist_play_worker = worker
        worker.finished_channel.connect(self._on_playlist_play_loaded)
        worker.start()

    def _on_playlist_play_loaded(self, ok: bool, payload: dict, error_msg: str, request_id: int, _append: bool):
        if request_id != self._play_request_id:
            return
        self.load_progress.hide()
        items = list(payload.get("items") or []) if ok else []
        if not items:
            self.subtitle_lbl.setText(f"No se pudo cargar la playlist: {error_msg[:90] if error_msg else 'sin videos'}")
            QMessageBox.warning(
                self,
                "Playlist no disponible",
                f"No se encontraron videos reproducibles en esta playlist.\n{error_msg}",
            )
            return
        self.queue = items
        self.queue_index = 0
        self.play_item(items[0], from_list=False)

    def play_item(
        self,
        item: dict,
        from_list: bool = False,
        from_related: bool = False,
        preserve_position_ms: int = 0,
        seamless_switch: bool = False,
        override_quality: str = "",
    ):
        is_pl = bool(item.get("is_playlist")) or (
            "/playlist" in str(item.get("url") or "").lower()
            and "list=" in str(item.get("url") or "").lower()
        )
        if is_pl and not str(item.get("local_path") or "").strip():
            self._play_playlist_item(item)
            return

        target_key = self._item_dedup_key(item)
        is_same_item = (
            self.current_playing_item is not None
            and self._item_dedup_key(self.current_playing_item) == target_key
        )
        do_seamless = bool(seamless_switch and is_same_item)

        if not do_seamless:
            if from_related:
                rest = [x for x in self.related_items if self._item_dedup_key(x) != target_key]
                self.queue = [item] + rest
                self.queue_index = 0
            elif from_list and self.current_items:
                self.queue = [x for x in self.current_items if not x.get("is_playlist")]
                found_idx = -1
                for i, cand in enumerate(self.queue):
                    if self._item_dedup_key(cand) == target_key:
                        found_idx = i
                        break
                if found_idx >= 0:
                    self.queue_index = found_idx
                else:
                    self.queue.insert(0, item)
                    self.queue_index = 0
            elif not self.queue:
                self.queue = [item]
                self.queue_index = 0
            else:
                for i, cand in enumerate(self.queue):
                    if self._item_dedup_key(cand) == target_key:
                        self.queue_index = i
                        break

        self._detach_resolve_worker()
        self._play_request_id += 1
        req_id = self._play_request_id
        self.current_playing_item = item
        self.current_playing_kind = item.get("kind", "music")
        self._pending_resume_ms = max(0, int(preserve_position_ms or 0))
        self._seamless_switch_in_flight = do_seamless
        if do_seamless:
            self._seamless_switch_was_paused = (
                self.player is not None
                and self.player.playbackState() == QMediaPlayer.PlaybackState.PausedState
            )
            self._last_known_good_pos_ms = max(self._last_known_good_pos_ms, self._pending_resume_ms)
            self._seek_target_ms = self._pending_resume_ms
            self._seek_grace_until = time.monotonic() + 2.2
            q_mode_lbl = (override_quality or self._effective_quality_mode()).upper()
            self.p_meta_lbl.setText(f"Cambiando a {q_mode_lbl} sin reiniciar...")
            if self._ffmpeg_dir is None:
                self._ffmpeg_dir = find_ffmpeg_dir()
            q_mode = (override_quality or self._effective_quality_mode()).strip().lower()
            use_slave = isinstance(self.player, VlcMediaPlayer)
            if use_slave:
                cached_pair = get_cached_stream_pair(item, quality_mode=q_mode, allow_slave_audio=True)
                if cached_pair is not None:
                    v_url, a_url, kind, resolved_title, actual_label = cached_pair
                    self._on_stream_ready(True, v_url, a_url, kind, resolved_title, actual_label, item, "", req_id)
                    return
            else:
                cached_stream = get_cached_stream(item, ffmpeg_dir=self._ffmpeg_dir, quality_mode=q_mode)
                if cached_stream is not None:
                    stream_url, kind, resolved_title = cached_stream
                    self._on_stream_ready(True, stream_url, "", kind, resolved_title, q_mode.upper(), item, "", req_id)
                    return
            worker = ResolveStreamThread(
                item,
                self._ffmpeg_dir,
                quality_mode=q_mode,
                request_id=req_id,
                allow_slave_audio=use_slave,
                parent=self,
            )
            worker.stream_ready.connect(self._on_stream_ready, Qt.ConnectionType.QueuedConnection)
            self.resolve_worker = worker
            worker.start()
            return

        self._seamless_switch_was_paused = False
        if not is_same_item or self._pending_resume_ms <= 0:
            self._stream_fallback_used = False
            self._last_known_good_pos_ms = self._pending_resume_ms
            self.library.add_history(item)
            self._home_dirty = True
            self._remember_session_item(item)
            self._trim_queue_if_needed()
            self._current_quality_label = ""
            self.video_overlay.set_quality_badge(self._effective_quality_mode())
            self._schedule_comments_fetch(item)

        stop_active_remux()
        if self.player is not None:
            self.player.setSource(QUrl())
        if isinstance(self.video_widget, VlcVideoWidget):
            self.video_widget.reset_video_aspect()
        elif VIDEO_WIDGET_AVAILABLE and isinstance(self.video_widget, FittedVideoContainer):
            self.video_widget.reset_video_size()
        elif isinstance(self.video_widget, RoundedVideoView):
            self.video_widget.reset_crop()

        title = item.get("title") or "Reproduciendo"
        q_mode_lbl = self._effective_quality_mode().upper()
        self.p_title_lbl.setText(title)
        self.p_meta_lbl.setText(
            f"Cambiando a {q_mode_lbl} en tiempo real..."
            if self._pending_resume_ms > 0
            else f"Cargando stream nativo · {item.get('platform_name', '')}..."
        )
        self.mini_title_lbl.setText(title)
        self.mini_sub_lbl.setText(f"Cargando · {item.get('platform_name', '')}...")
        if self._pending_resume_ms <= 0:
            self.seek_slider.setRange(0, 0)
            self.time_cur_lbl.setText("0:00")
            dur_hint = int(item.get("duration") or 0) * 1000
            self.time_tot_lbl.setText(_ms_to_clock(dur_hint) if dur_hint > 0 else "0:00")
        self._update_player_fav_icon()

        thumb_url = item.get("thumbnail") or ""
        cached = self.thumb_cache.request(thumb_url, MediaCard.THUMB_W, MediaCard.THUMB_H) if thumb_url else None
        if cached is not None:
            self.mini_thumb.setPixmap(round_pixmap(cached, 48, 48, 12))
            self.player_big_art.setPixmap(round_pixmap(cached, 256, 256, 28))
        else:
            icon_name = "music_note" if self.current_playing_kind == "music" else "play_circle"
            pcolor = item.get("platform_color") or self.palette["primary"]
            self.mini_thumb.setPixmap(make_badge_pixmap(icon_name, pcolor, "#FFFFFF", 48, 12))
            self.player_big_art.setPixmap(make_badge_pixmap(icon_name, self.palette["surface_container_high"], pcolor, 220, 32))
        if hasattr(self, "pip_window"):
            self._pip_dismissed = False
            self.pip_window.set_item(item, pm=cached)

        ch_url = str(item.get("channel_url") or "").strip()
        ch_name = str(item.get("artist") or item.get("platform_name") or "Canal").strip()
        self._current_channel_profile = {
            "id": str(item.get("channel_id") or ""),
            "name": ch_name,
            "url": ch_url,
            "avatar": str(item.get("channel_avatar") or ""),
            "subscribers_text": str(item.get("channel_subscribers_text") or ""),
        }
        self.p_channel_name_lbl.setText(ch_name)
        self.p_channel_subs_lbl.setText(
            str(item.get("channel_subscribers_text") or item.get("platform_name") or "")
        )
        self._current_channel_avatar_url = str(item.get("channel_avatar") or "").strip()
        if self._current_channel_avatar_url:
            av_pm = self.thumb_cache.request(self._current_channel_avatar_url, 120, 120)
            if av_pm is not None:
                self.p_channel_avatar.setPixmap(round_pixmap(av_pm, 42, 42, 21))
            else:
                pcolor = str(item.get("platform_color") or self.palette["primary"])
                self.p_channel_avatar.setPixmap(make_initial_avatar(ch_name, pcolor, 42))
        else:
            pcolor = str(item.get("platform_color") or self.palette["primary"])
            self.p_channel_avatar.setPixmap(make_initial_avatar(ch_name, pcolor, 42))

        self.p_channel_btn.setVisible(bool(ch_url))
        self.p_channel_btn.setToolTip(f"Ver videos del canal: {ch_name}" if ch_url else "")
        self.p_sub_btn.setVisible(bool(ch_url))
        self._update_channel_sub_btn(ch_url)

        self._desc_expanded = False
        if hasattr(self, "p_info_scroll"):
            self.p_info_scroll.verticalScrollBar().setValue(0)
        vid_key = str(item.get("url") or item.get("id") or "")
        cached_desc = self._video_desc_cache.get(vid_key, "")
        self._set_video_description(cached_desc if cached_desc else "Cargando descripción...")
        self._deferred_meta_timer.stop()
        self._pending_meta_item = item
        self._pending_meta_need_desc = not bool(cached_desc)
        self.related_items = []

        keep_pip = (
            hasattr(self, "pip_window")
            and self.pip_window.isVisible()
            and self.main_stack.currentWidget() != self.player_page
        )
        self._loading_safety_timer.stop()
        if keep_pip:
            self._sync_pip_visibility()
        elif self.current_playing_kind == "video" and not str(item.get("local_path") or "").strip():
            q_label = self._effective_quality_mode().upper()
            self._show_video_loading_stage(item, f"Resolviendo stream {q_label}...", thumb=cached)
        else:
            self._update_stage_visibility(self.current_playing_kind)
        self._rebuild_queue_panel()
        if not keep_pip:
            self.show_player_page()

        if not MULTIMEDIA_AVAILABLE or self.player is None:
            self.p_meta_lbl.setText("QtMultimedia no disponible; usa Descargar o Enlace externo.")
            return

        local_path = str(item.get("local_path") or "").strip()
        if local_path and Path(local_path).is_file():
            self._available_qualities = []
            self._on_stream_ready(
                True,
                QUrl.fromLocalFile(local_path).toString(),
                "",
                self.current_playing_kind,
                title,
                "Local",
                item,
                "",
                req_id,
            )
            return

        if self._ffmpeg_dir is None:
            self._ffmpeg_dir = find_ffmpeg_dir()
        q_mode = self._effective_quality_mode()
        use_slave = isinstance(self.player, VlcMediaPlayer)

        if use_slave:
            cached_pair = get_cached_stream_pair(item, quality_mode=q_mode, allow_slave_audio=True)
            if cached_pair is not None:
                v_url, a_url, kind, resolved_title, actual_label = cached_pair
                self._on_stream_ready(True, v_url, a_url, kind, resolved_title, actual_label, item, "", req_id)
                self._start_qualities_fetch(item)
                return
        else:
            cached_stream = get_cached_stream(item, ffmpeg_dir=self._ffmpeg_dir, quality_mode=q_mode)
            if cached_stream is not None:
                stream_url, kind, resolved_title = cached_stream
                self._on_stream_ready(True, stream_url, "", kind, resolved_title, q_mode.upper(), item, "", req_id)
                self._start_qualities_fetch(item)
                return

        worker = ResolveStreamThread(
            item,
            self._ffmpeg_dir,
            quality_mode=q_mode,
            request_id=req_id,
            allow_slave_audio=use_slave,
            parent=self,
        )
        worker.stream_ready.connect(self._on_stream_ready, Qt.ConnectionType.QueuedConnection)
        self.resolve_worker = worker
        worker.start()

    def _show_video_loading_stage(self, item: dict, phase_text: str, thumb: QPixmap | None = None):
        if self.video_widget is None:
            return
        self.video_frame.hide()
        self.audio_frame.hide()
        self.loading_stage.show()
        sub = " · ".join(p for p in (item.get("artist"), item.get("platform_name")) if p)
        self.loading_stage.start_loading(
            str(item.get("title") or "Cargando video"),
            sub,
            phase_text,
            thumb=thumb,
        )

    def _reveal_video_stage(self):
        self._loading_safety_timer.stop()
        if self.current_playing_kind != "video" or self.video_widget is None:
            return
        if self.main_stack.currentWidget() != self.player_page:
            self._sync_pip_visibility()
            return
        self.loading_stage.stop_loading()
        self.loading_stage.hide()
        self.audio_frame.hide()
        self.video_frame.show()
        QTimer.singleShot(0, lambda: (self._sync_inline_video_geometry(), self._sync_video_overlay(force_show_controls=True)))

    def _active_media_stage(self) -> QWidget | None:
        if self.main_stack.currentWidget() != self.player_page:
            return None
        if self.video_frame.isVisible():
            return self.video_frame
        if self.audio_frame.isVisible():
            return self.audio_frame
        return None

    def _set_player_cursor_hidden(self, hidden: bool):
        flag = bool(hidden) and self._player_fullscreen
        if flag == getattr(self, "_player_cursor_hidden", False):
            return
        self._player_cursor_hidden = flag
        target_cursor = Qt.CursorShape.BlankCursor if flag else Qt.CursorShape.ArrowCursor
        self.setCursor(target_cursor)
        if self.video_widget is not None:
            self.video_widget.setCursor(target_cursor)
            if isinstance(self.video_widget, VlcVideoWidget):
                self.video_widget.surface.setCursor(target_cursor)

    def _hide_video_overlay(self):
        self._overlay_hide_timer.stop()
        if hasattr(self, "video_overlay") and self.video_overlay.isVisible():
            self.video_overlay.hide()
        if not self._player_fullscreen:
            self._set_player_cursor_hidden(False)

    def eventFilter(self, obj, event):
        if self._player_fullscreen and obj in (
            getattr(self, "video_widget", None),
            getattr(getattr(self, "video_widget", None), "surface", None),
        ):
            etype = event.type()
            if etype == QEvent.Type.MouseMove:
                self._on_overlay_user_activity()
            elif etype == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton:
                self._on_overlay_user_activity()
                self._fs_single_click_timer.start()
                return True
            elif etype == QEvent.Type.MouseButtonDblClick and event.button() == Qt.MouseButton.LeftButton:
                self._fs_single_click_timer.stop()
                self.toggle_player_fullscreen()
                return True
        return super().eventFilter(obj, event)

    def _on_vlc_video_size(self, vw: int, vh: int):
        if isinstance(self.video_widget, VlcVideoWidget):
            self.video_widget.set_video_aspect(vw, vh)
            self._update_video_stage_height()
            QTimer.singleShot(0, lambda: self._sync_video_overlay(force_show_controls=False))

    def _calc_feed_cols(self) -> int:
        return self._current_metrics().feed_cols

    def _update_player_responsive_layout(self):
        if self._player_fullscreen or not hasattr(self, "queue_panel"):
            return
        m = self._current_metrics()
        if m.is_player_stacked:
            self.player_body_layout.setDirection(QBoxLayout.Direction.TopToBottom)
            self.queue_panel.setMinimumWidth(0)
            self.queue_panel.setMaximumWidth(16777215)
            self.queue_panel.setMaximumHeight(max(150, int(self.height() * 0.30)))
            mx, my, gap = 10, 8, 8
        else:
            self.player_body_layout.setDirection(QBoxLayout.Direction.LeftToRight)
            q_w = m.queue_panel_width
            self.queue_panel.setMaximumHeight(16777215)
            if self.queue_panel.width() != q_w:
                self.queue_panel.setFixedWidth(q_w)
            if m.width >= 1800:
                mx, my, gap = 30, 16, 20
            elif m.width >= 1500:
                mx, my, gap = 26, 15, 18
            elif m.width >= 1180:
                mx, my, gap = 22, 14, 16
            else:
                mx, my, gap = 18, 12, 14
        cur_m = self.player_outer_layout.contentsMargins()
        if (cur_m.left(), cur_m.top(), cur_m.right(), cur_m.bottom()) != (mx, my, mx, my):
            self.player_outer_layout.setContentsMargins(mx, my, mx, my)
        if self.player_body_layout.spacing() != gap:
            self.player_body_layout.setSpacing(gap)

    def _update_video_stage_height(self):
        if not hasattr(self, "player_left_container"):
            return
        if self._player_fullscreen:
            self.video_frame.setMinimumHeight(0)
            self.video_frame.setMaximumHeight(16777215)
            self.audio_frame.setMinimumHeight(0)
            self.audio_frame.setMaximumHeight(16777215)
            self.loading_stage.setMinimumHeight(0)
            self.loading_stage.setMaximumHeight(16777215)
            self.video_frame.updateGeometry()
            return
        self._update_player_responsive_layout()
        m = self._current_metrics()
        q_w = self.queue_panel.width() if (hasattr(self, "queue_panel") and not m.is_player_stacked) else 0
        avail_w = self.player_left_container.width()
        if avail_w < 120:
            avail_w = max(320, self.width() - m.rail_width - q_w - 48)
        avail_h = self.player_left_container.height()
        if avail_h < 180:
            avail_h = max(260, self.height() - 28)
        aspect_ratio = 9.0 / 16.0
        if isinstance(self.video_widget, VlcVideoWidget) and self.video_widget._aspect_w > 0:
            real_ratio = self.video_widget._aspect_h / max(1.0, self.video_widget._aspect_w)
            aspect_ratio = max(0.42, min(0.75, real_ratio))
        ideal_h = int(round(avail_w * aspect_ratio))
        if m.is_player_stacked:
            reserve_h = 110
            max_for_layout = max(160, int(avail_h * 0.62))
            target_h = max(160, min(420, ideal_h, max_for_layout))
        else:
            reserve_h = 230 if avail_h < 760 else max(255, int(avail_h * 0.30))
            max_for_layout = max(220, avail_h - reserve_h)
            target_h = max(200, min(900, ideal_h, max_for_layout))
        self.video_frame.setFixedHeight(target_h)
        self.audio_frame.setFixedHeight(max(180 if m.is_player_stacked else 240, target_h))
        self.loading_stage.setFixedHeight(target_h)
        QTimer.singleShot(0, self._sync_inline_video_geometry)

    def _sync_video_overlay(self, force_show_controls: bool = False):
        if not hasattr(self, "video_overlay"):
            return
        if not self.isVisible() or (self.windowState() & Qt.WindowState.WindowMinimized):
            self._hide_video_overlay()
            self._set_player_cursor_hidden(False)
            return
        if QApplication.activeModalWidget() is not None:
            self._hide_video_overlay()
            self._set_player_cursor_hidden(False)
            return
        active_popup = QApplication.activePopupWidget()
        if active_popup is not None and not self._quality_menu_open:
            self._hide_video_overlay()
            self._set_player_cursor_hidden(False)
            return
        active_win = QApplication.activeWindow()
        if active_win not in (self, self.video_overlay) and not (self._quality_menu_open and active_popup is not None):
            self._hide_video_overlay()
            self._set_player_cursor_hidden(False)
            return
        stage = self._active_media_stage()
        if stage is None or stage.width() < 40 or stage.height() < 40:
            self._hide_video_overlay()
            self._set_player_cursor_hidden(False)
            return

        is_video = (stage is self.video_frame)
        anchor = stage
        radius = 26.0
        if is_video and isinstance(self.video_widget, VlcVideoWidget):
            anchor = self.video_widget.overlay_anchor_widget()
            radius = self.video_widget.corner_radius()
        elif is_video and VIDEO_WIDGET_AVAILABLE and isinstance(self.video_widget, FittedVideoContainer):
            anchor = self.video_widget.native_video
            radius = 0.0 if self._player_fullscreen else 20.0
        elif is_video:
            radius = 0.0 if self._player_fullscreen else 22.0

        if is_video and self._player_fullscreen and not force_show_controls and not self.video_overlay.controls_are_visible():
            self._hide_video_overlay()
            return

        top_left = anchor.mapToGlobal(QPoint(0, 0))
        if is_video and self._player_fullscreen:
            scale = max(0.75, min(1.35, min(anchor.width() / 960.0, anchor.height() / 540.0)))
            strip_h = max(92, min(anchor.height(), min(168, int(round(126 * scale)))))
            strip_y = top_left.y() + max(0, anchor.height() - strip_h)
            target_geom = (top_left.x(), strip_y, anchor.width(), strip_h)
        else:
            target_geom = (top_left.x(), top_left.y(), anchor.width(), anchor.height())

        cur_geom = (self.video_overlay.x(), self.video_overlay.y(), self.video_overlay.width(), self.video_overlay.height())
        if target_geom != cur_geom:
            self.video_overlay.setGeometry(*target_geom)
        self.video_overlay.adapt_to_canvas(anchor.width(), anchor.height())

        self.video_overlay.set_fullscreen_mode(self._player_fullscreen)
        self.video_overlay.set_auto_hide_mode(is_video)
        self.video_overlay.set_corner_radius(0.0 if (is_video and self._player_fullscreen) else radius)

        if force_show_controls or not is_video:
            self._set_player_cursor_hidden(False)
            self.video_overlay.set_controls_visible(True)
            if is_video:
                is_playing = self.player is not None and self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState
                if is_playing and not self._seeking and not self._quality_menu_open and not self.video_overlay.is_cursor_inside_bar():
                    self._overlay_hide_timer.start()
                else:
                    self._overlay_hide_timer.stop()

        if not self.video_overlay.isVisible():
            self.video_overlay.show()
            self.video_overlay.raise_()

    def _on_overlay_poll_tick(self):
        if not self.isVisible() or (self.windowState() & Qt.WindowState.WindowMinimized):
            self._overlay_poll_timer.stop()
            self._hide_video_overlay()
            self._set_player_cursor_hidden(False)
            return
        if self.main_stack.currentWidget() != self.player_page:
            self._overlay_poll_timer.stop()
            self._hide_video_overlay()
            self._set_player_cursor_hidden(False)
            return
        stage = self._active_media_stage()
        if stage is None:
            self._hide_video_overlay()
            self._set_player_cursor_hidden(False)
            return

        if stage is not self.video_frame:
            self._set_player_cursor_hidden(False)
            self._sync_video_overlay(force_show_controls=False)
            return

        cursor = QCursor.pos()
        stage_rect = stage.rect()
        local_pos = stage.mapFromGlobal(cursor)
        inside = stage_rect.contains(local_pos)
        just_entered = inside and not self._was_inside_stage
        self._was_inside_stage = inside
        is_playing = self.player is not None and self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState

        if not is_playing or self._quality_menu_open or self._seeking:
            self._overlay_hide_timer.stop()
            self._set_player_cursor_hidden(False)
            self._last_overlay_cursor = cursor
            self._sync_video_overlay(force_show_controls=True)
            return

        if not inside:
            self._set_player_cursor_hidden(False)
            self.video_overlay._refresh_cursor_shape(True)
            self._last_overlay_cursor = cursor
            if self.video_overlay.isVisible() and self.video_overlay.controls_are_visible():
                if not self._overlay_hide_timer.isActive():
                    self._overlay_hide_timer.start()
            elif not self._player_fullscreen:
                self._sync_video_overlay(force_show_controls=False)
            return

        inside_bar = self.video_overlay.isVisible() and self.video_overlay.is_cursor_inside_bar()
        if inside_bar:
            self._overlay_hide_timer.stop()
            self._set_player_cursor_hidden(False)
            self._last_overlay_cursor = cursor
            self._sync_video_overlay(force_show_controls=True)
            return

        if just_entered or cursor != self._last_overlay_cursor:
            self._last_overlay_cursor = cursor
            self._set_player_cursor_hidden(False)
            self._sync_video_overlay(force_show_controls=True)
            return

        if self.video_overlay.isVisible() and self.video_overlay.controls_are_visible():
            if not self._overlay_hide_timer.isActive():
                self._overlay_hide_timer.start()
        elif self._player_fullscreen:
            self._set_player_cursor_hidden(True)
            self._hide_video_overlay()
        else:
            self._sync_video_overlay(force_show_controls=False)

    def _on_overlay_user_activity(self):
        if not hasattr(self, "video_overlay"):
            return
        self._last_overlay_cursor = QCursor.pos()
        self._was_inside_stage = True
        self._set_player_cursor_hidden(False)
        self._sync_video_overlay(force_show_controls=True)

    def _on_overlay_hide_timeout(self):
        if self._active_media_stage() is not self.video_frame:
            return
        if self._seeking or self._quality_menu_open or self.video_overlay.is_cursor_inside_bar():
            self._overlay_hide_timer.start()
            return
        is_playing = self.player is not None and self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState
        if is_playing:
            if self._player_fullscreen:
                self.video_overlay.set_controls_visible(False)
                self._hide_video_overlay()
                self._set_player_cursor_hidden(True)
            else:
                self.video_overlay.set_controls_visible(False)

    def _update_channel_sub_btn(self, channel_url: str):
        is_sub = bool(channel_url) and self.library.is_subscribed(channel_url)
        self.p_sub_btn.setText("Suscrito" if is_sub else "Suscribirse")
        self.p_sub_btn.setProperty("subscribed", "true" if is_sub else "false")
        self.p_sub_btn.style().unpolish(self.p_sub_btn)
        self.p_sub_btn.style().polish(self.p_sub_btn)

    def toggle_current_channel_sub(self):
        ch_url = str((self._current_channel_profile or {}).get("url") or "").strip()
        if not ch_url:
            return
        self.library.toggle_subscription(self._current_channel_profile)
        self._update_channel_sub_btn(ch_url)

    def _scroll_player_info_to(self, target_widget: QWidget | None):
        if not hasattr(self, "p_info_scroll") or target_widget is None:
            return
        vbar = self.p_info_scroll.verticalScrollBar()
        if vbar is None:
            return
        prev_anim = getattr(self, "_info_scroll_anim", None)
        if prev_anim is not None:
            prev_anim.stop()
        target_y = max(0, min(vbar.maximum(), int(target_widget.y())))
        anim = QPropertyAnimation(vbar, b"value", self)
        anim.setDuration(280)
        anim.setStartValue(vbar.value())
        anim.setEndValue(target_y)
        anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._info_scroll_anim = anim
        anim.start()

    @staticmethod
    def _parse_yt_t_param(raw_t: str) -> int:
        val = str(raw_t or "").strip().lower()
        if not val:
            return 0
        if val.rstrip("s").isdigit():
            return int(val.rstrip("s"))
        m = re.match(r"^(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?$", val)
        if m and any(m.groups()):
            h = int(m.group(1) or 0)
            mn = int(m.group(2) or 0)
            s = int(m.group(3) or 0)
            return h * 3600 + mn * 60 + s
        return 0

    def _on_rich_link_activated(self, raw_link: str):
        link = str(raw_link or "").strip()
        if not link:
            return

        if link.startswith("niki-seek://"):
            try:
                sec = max(0, int(link.split("://", 1)[1]))
            except (TypeError, ValueError):
                return
            pos_ms = sec * 1000
            self._seek_target_ms = pos_ms
            self._seek_grace_until = time.monotonic() + 0.45
            self.seek_slider.setValue(pos_ms)
            self.time_cur_lbl.setText(_ms_to_clock(pos_ms))
            if self.player is not None:
                self.player.setPosition(pos_ms)
            return

        link = _unwrap_redirect_url(link)
        parsed = urllib.parse.urlparse(link)
        host = parsed.netloc.lower()
        path = parsed.path.rstrip("/")
        path_low = path.lower()
        qs = urllib.parse.parse_qs(parsed.query)

        if "youtube.com" in host or "youtu.be" in host:
            if (
                path_low.startswith("/@")
                or path_low.startswith("/channel/")
                or path_low.startswith("/c/")
                or path_low.startswith("/user/")
            ):
                self.open_channel_catalog(link, "Canal de YouTube")
                return

            if path_low == "/playlist" and "list" in qs:
                self.open_channel_catalog(link, "Playlist de YouTube")
                return

            vid_id = ""
            if "youtu.be" in host and path.strip("/"):
                vid_id = path.strip("/").split("/")[0]
            elif path_low == "/watch" and "v" in qs:
                vid_id = (qs.get("v") or [""])[0].strip()
            elif path_low.startswith("/shorts/"):
                vid_id = path.split("/shorts/", 1)[1].strip("/").split("/")[0]

            if vid_id:
                start_s = self._parse_yt_t_param((qs.get("t") or qs.get("start") or [""])[0])
                is_music = "music.youtube.com" in host
                item = {
                    "id": vid_id,
                    "title": f"Video de YouTube ({vid_id})",
                    "artist": "YouTube",
                    "album": "",
                    "duration": 0,
                    "duration_text": "",
                    "views": 0,
                    "views_text": "",
                    "url": f"https://{'music' if is_music else 'www'}.youtube.com/watch?v={vid_id}",
                    "thumbnail": f"https://i.ytimg.com/vi/{vid_id}/hqdefault.jpg",
                    "platform": "yt_music" if is_music else "youtube",
                    "platform_name": "YT Music" if is_music else "YouTube",
                    "platform_color": "#FF0033" if is_music else "#FF0000",
                    "kind": "music" if is_music else "video",
                    "stream_direct": "",
                    "download_query": "",
                    "downloadable": True,
                }
                self.play_item(item, from_list=False, preserve_position_ms=start_s * 1000)
                return

        QDesktopServices.openUrl(QUrl(link))

    def _set_video_description(self, text: str):
        clean = (text or "").strip()
        self._current_full_description = clean
        link_color = self.palette["primary"]
        if not clean:
            self.p_desc_lbl.setText(_linkify_rich_text("Sin descripción disponible.", link_color, enable_timestamps=False))
            self.p_desc_toggle_btn.hide()
            return
        limit_chars = 220
        lines = clean.splitlines()
        is_long = len(clean) > limit_chars or len(lines) > 3
        if is_long and not self._desc_expanded:
            preview = "\n".join(lines[:3])
            if len(preview) > limit_chars:
                preview = preview[:limit_chars].rstrip()
            self.p_desc_lbl.setText(_linkify_rich_text(preview + "…", link_color, enable_timestamps=True))
            self.p_desc_toggle_btn.setText("Mostrar más")
            self.p_desc_toggle_btn.show()
        else:
            shown = clean if len(clean) <= 8000 else clean[:8000].rstrip() + "…"
            self.p_desc_lbl.setText(_linkify_rich_text(shown, link_color, enable_timestamps=True))
            if is_long:
                self.p_desc_toggle_btn.setText("Mostrar menos")
                self.p_desc_toggle_btn.show()
            else:
                self.p_desc_toggle_btn.hide()

    def toggle_description_expand(self):
        self._desc_expanded = not self._desc_expanded
        self._set_video_description(self._current_full_description)
        if not self._desc_expanded and hasattr(self, "p_info_scroll"):
            self.p_info_scroll.verticalScrollBar().setValue(0)
        QTimer.singleShot(0, lambda: self._sync_video_overlay(force_show_controls=False))

    def _detach_meta_worker(self):
        worker = self._player_meta_worker
        self._player_meta_worker = None
        if worker is not None:
            self._retire_worker(worker, worker.meta_ready, self._on_player_channel_meta_ready, self._pending_meta_workers)

    def _start_player_meta_fetch(self, item: dict, need_desc: bool = True):
        self._detach_meta_worker()
        self._player_meta_req_id += 1
        req_id = self._player_meta_req_id
        ch_url = str(item.get("channel_url") or "").strip()
        vid_url = str(item.get("url") or "").strip()
        if not ch_url and not vid_url:
            self._set_video_description("")
            return
        worker = PlayerChannelMetaThread(req_id, ch_url, vid_url, need_desc=need_desc, parent=self)
        worker.meta_ready.connect(self._on_player_channel_meta_ready, Qt.ConnectionType.QueuedConnection)
        self._player_meta_worker = worker
        worker.start()

    def _on_player_channel_meta_ready(self, req_id: int, profile: dict, description: str):
        if req_id != self._player_meta_req_id or self.current_playing_item is None:
            return
        if isinstance(profile, dict) and profile:
            self._current_channel_profile.update({k: v for k, v in profile.items() if v})
            if profile.get("name"):
                self.p_channel_name_lbl.setText(str(profile["name"]))
            if profile.get("subscribers_text"):
                self.p_channel_subs_lbl.setText(str(profile["subscribers_text"]))
            av_url = str(profile.get("avatar") or "").strip()
            if av_url:
                self._current_channel_avatar_url = av_url
                self.current_playing_item["channel_avatar"] = av_url
                av_pm = self.thumb_cache.request(av_url, 120, 120)
                if av_pm is not None:
                    self.p_channel_avatar.setPixmap(round_pixmap(av_pm, 42, 42, 21))
            ch_url = str(self._current_channel_profile.get("url") or "").strip()
            if ch_url:
                self.p_sub_btn.setVisible(True)
                self.p_channel_btn.setVisible(True)
                self._update_channel_sub_btn(ch_url)
        vid_key = str(self.current_playing_item.get("url") or self.current_playing_item.get("id") or "")
        if description:
            self._video_desc_cache[vid_key] = description
            max_descs = 12 if LOW_END_PC else 40
            while len(self._video_desc_cache) > max_descs:
                oldest = next(iter(self._video_desc_cache))
                self._video_desc_cache.pop(oldest, None)
            self._set_video_description(description)
        elif not self._video_desc_cache.get(vid_key):
            self._set_video_description("")

    def _clear_comments_list(self):
        while self.p_comments_list_layout.count():
            it = self.p_comments_list_layout.takeAt(0)
            w = it.widget()
            if w is not None:
                w.deleteLater()
        self._comment_cards.clear()

    def _detach_comments_worker(self):
        worker = self._comments_worker
        self._comments_worker = None
        if worker is not None:
            self._retire_worker(worker, worker.comments_ready, self._on_comments_ready, self._pending_comments_workers)

    def _schedule_comments_fetch(self, item: dict):
        if not hasattr(self, "p_comments_status_lbl"):
            return
        self._comments_delay_timer.stop()
        self._detach_comments_worker()
        self._pending_comments_item = item
        vid_key = str(item.get("url") or item.get("id") or "").strip()
        if vid_key in self._video_comments_cache:
            self._render_comments(self._video_comments_cache[vid_key], "")
            return
        self._clear_comments_list()
        self.p_comments_count_lbl.setText("0")
        if "youtu" not in vid_key.lower() or str(item.get("local_path") or "").strip():
            self.p_comments_status_lbl.setText("Comentarios disponibles solo para videos de YouTube.")
            self.p_comments_status_lbl.show()
            return
        self.p_comments_status_lbl.setText("Cargando comentarios...")
        self.p_comments_status_lbl.show()
        self._comments_delay_timer.start()

    def _on_comments_delay_fire(self):
        if self.main_stack.currentWidget() != self.player_page:
            return
        item = self._pending_comments_item
        if item is not None and item is self.current_playing_item:
            self._start_comments_fetch(item, force=False)

    def _start_comments_fetch(self, item: dict | None, force: bool = False):
        if not item:
            return
        vid_key = str(item.get("url") or item.get("id") or "").strip()
        if not force and vid_key in self._video_comments_cache:
            self._render_comments(self._video_comments_cache[vid_key], "")
            return
        if "youtu" not in vid_key.lower() or str(item.get("local_path") or "").strip():
            self._clear_comments_list()
            self.p_comments_count_lbl.setText("0")
            self.p_comments_status_lbl.setText("Comentarios disponibles solo para videos de YouTube.")
            self.p_comments_status_lbl.show()
            return
        self._detach_comments_worker()
        self._comments_req_id += 1
        req_id = self._comments_req_id
        self._clear_comments_list()
        self.p_comments_count_lbl.setText("0")
        self.p_comments_status_lbl.setText("Cargando comentarios...")
        self.p_comments_status_lbl.show()
        worker = VideoCommentsThread(req_id, vid_key, limit=15, parent=self)
        worker.comments_ready.connect(self._on_comments_ready, Qt.ConnectionType.QueuedConnection)
        self._comments_worker = worker
        worker.start()

    def _on_comments_ready(self, req_id: int, ok: bool, comments: list, message: str):
        if req_id != self._comments_req_id or self.current_playing_item is None:
            return
        vid_key = str(self.current_playing_item.get("url") or self.current_playing_item.get("id") or "").strip()
        if ok:
            self._video_comments_cache[vid_key] = list(comments or [])
            max_comments_cache = 8 if LOW_END_PC else 30
            while len(self._video_comments_cache) > max_comments_cache:
                oldest = next(iter(self._video_comments_cache))
                self._video_comments_cache.pop(oldest, None)
            self._render_comments(self._video_comments_cache[vid_key], message)
        else:
            self._clear_comments_list()
            self.p_comments_count_lbl.setText("0")
            self.p_comments_status_lbl.setText(message or "No se pudieron cargar comentarios.")
            self.p_comments_status_lbl.show()

    def _render_comments(self, comments: list[dict], empty_msg: str = ""):
        self._clear_comments_list()
        self.p_comments_count_lbl.setText(str(len(comments)))
        if not comments:
            self.p_comments_status_lbl.setText(empty_msg or "Este video no tiene comentarios públicos.")
            self.p_comments_status_lbl.show()
            return
        self.p_comments_status_lbl.hide()
        for c in comments:
            card = CommentCard(c, self.palette)
            card.link_activated.connect(self._on_rich_link_activated)
            self.p_comments_list_layout.addWidget(card)
            self._comment_cards.append(card)
        self._schedule_lazy_thumbs(90)

    def _on_vlc_status_msg(self, text: str):
        self.p_meta_lbl.setText(text)
        if self.loading_stage.isVisible():
            self.loading_stage.set_phase(text, -1)

    def _on_vlc_buffering(self, pct: int):
        if self.loading_stage.isVisible():
            self.loading_stage.set_phase("Almacenando en búfer...", pct)

    def _update_stage_visibility(self, kind: str, keep_loading: bool = False):
        if kind == "video" and (self.video_widget is not None):
            self.audio_frame.hide()
            if keep_loading:
                self.video_frame.hide()
                self.video_widget.hide()
                self.loading_stage.show()
            else:
                self.loading_stage.stop_loading()
                self.loading_stage.hide()
                self.video_frame.show()
                QTimer.singleShot(0, self._sync_inline_video_geometry)
            if self.player and not isinstance(self.player, (AvMediaPlayer, VlcMediaPlayer)):
                if VIDEO_WIDGET_AVAILABLE and isinstance(self.video_widget, FittedVideoContainer):
                    if self.player.videoOutput() is not self.video_widget.native_video:
                        self.player.setVideoOutput(self.video_widget.native_video)
                elif VIDEO_SINK_AVAILABLE and isinstance(self.video_widget, RoundedVideoView):
                    if self.player.videoSink() is not self.video_widget.video_sink:
                        self.player.setVideoSink(self.video_widget.video_sink)
                elif self.video_widget is not None:
                    if self.player.videoOutput() is not self.video_widget:
                        self.player.setVideoOutput(self.video_widget)
        else:
            self._loading_safety_timer.stop()
            self.loading_stage.stop_loading()
            self.loading_stage.hide()
            self.video_frame.hide()
            if self.video_widget is not None:
                self.video_widget.hide()
            self.audio_frame.show()
            if self.player and not isinstance(self.player, (AvMediaPlayer, VlcMediaPlayer)) and not VIDEO_WIDGET_AVAILABLE and VIDEO_SINK_AVAILABLE:
                if self.player.videoSink() is not None:
                    self.player.setVideoSink(None)

    def _on_stream_ready(
        self,
        ok: bool,
        stream_url: str,
        audio_url: str,
        kind: str,
        title: str,
        actual_label: str,
        item: dict,
        err: str,
        request_id: int = -1,
    ):
        if request_id >= 0 and request_id != self._play_request_id:
            return
        if self.current_playing_item is None:
            return
        if request_id < 0 and self._item_dedup_key(item) != self._item_dedup_key(self.current_playing_item):
            return
        if not ok or not stream_url:
            self._loading_safety_timer.stop()
            self.loading_stage.stop_loading()
            self.loading_stage.hide()
            self.p_meta_lbl.setText(f"No se pudo reproducir: {err[:100]}")
            self.mini_sub_lbl.setText("Error al resolver stream")
            if self.autoplay_enabled and self._autoplay_consecutive_errors < 3:
                self._autoplay_consecutive_errors += 1
                self.p_meta_lbl.setText("Pista no disponible · saltando a la siguiente en tu radio...")
                QTimer.singleShot(350, lambda: self.play_next(auto_advance=True))
                return
            self._autoplay_consecutive_errors = 0
            QMessageBox.warning(
                self,
                "Reproducción no disponible",
                f"No se pudo obtener un flujo directo para reproducir:\n{err}\n\n"
                "Puedes descargarlo con el botón Descargar o abrir el enlace original.",
            )
            return

        self._autoplay_consecutive_errors = 0
        active_item = self.current_playing_item
        self.current_playing_kind = kind
        is_local_file = str(stream_url).startswith("file://")
        on_player_page = self.main_stack.currentWidget() == self.player_page
        keep_loading = on_player_page and (kind == "video") and not is_local_file
        if on_player_page:
            self._update_stage_visibility(kind, keep_loading=keep_loading)
            if keep_loading:
                shown_q = actual_label or self._effective_quality_mode().upper()
                self.loading_stage.set_phase(f"Conectando {shown_q}...", 0)
                self._loading_safety_timer.start(1400)
        elif hasattr(self, "pip_window") and not self._pip_dismissed:
            t_url = str(active_item.get("thumbnail") or "").strip()
            pip_pm = self.thumb_cache.request(t_url, MediaCard.THUMB_W, MediaCard.THUMB_H) if t_url else None
            pip_item = dict(active_item)
            if title:
                pip_item["title"] = title
            self.pip_window.set_item(pip_item, pm=pip_pm)
            self._sync_pip_visibility()

        q_label = (actual_label or self._effective_quality_mode().upper()).strip()
        self._current_quality_label = q_label
        self.video_overlay.set_quality_badge(q_label if kind == "video" else "Audio")
        meta_parts = [p for p in (active_item.get("artist"), active_item.get("platform_name"), active_item.get("views_text")) if p]
        meta_parts.append(q_label if kind == "video" else "Audio nativo")
        meta_txt = " · ".join(meta_parts)
        self.p_title_lbl.setText(title or active_item.get("title") or "Reproduciendo")
        self.p_meta_lbl.setText(meta_txt)
        self.mini_title_lbl.setText(title or active_item.get("title") or "Reproduciendo")
        self.mini_sub_lbl.setText(meta_txt)

        if os.name == "nt" and not isinstance(self.player, (AvMediaPlayer, VlcMediaPlayer)) and os.environ.get("QT_MEDIA_BACKEND", "ffmpeg") != "windows":
            _set_qt_media_guard(pending=True)
        was_seamless = bool(self._seamless_switch_in_flight)
        start_paused = bool(was_seamless and self._seamless_switch_was_paused)
        resume_ms = int(self._pending_resume_ms or 0)
        if was_seamless:
            live_now_ms = self._get_exact_playback_ms()
            if live_now_ms > resume_ms:
                resume_ms = live_now_ms
        self._pending_resume_ms = 0
        self._seamless_switch_in_flight = False
        self._seamless_switch_was_paused = False
        if resume_ms > 0:
            self._last_known_good_pos_ms = resume_ms
            self._seek_target_ms = resume_ms
            self._seek_grace_until = time.monotonic() + 2.0

        if hasattr(self, "pip_window"):
            if self._active_quality_override:
                self.pip_window.set_quality_badge(f"{self._active_quality_override.upper()} · Eco")
            elif kind == "video":
                self.pip_window.set_quality_badge(q_label)

        if isinstance(self.player, VlcMediaPlayer):
            dur_ms_hint = int(active_item.get("duration") or 0) * 1000
            self.player.setSourcePair(
                QUrl(stream_url),
                audio_url,
                resume_ms=resume_ms,
                duration_ms=dur_ms_hint,
                start_paused=start_paused,
            )
            self._non_vlc_pending_resume_ms = 0
            self.player.play()
        else:
            self._non_vlc_pending_resume_ms = resume_ms if resume_ms > 400 else 0
            self._non_vlc_resume_attempts = 0
            self.player.setSource(QUrl(stream_url))
            self.player.play()
            if start_paused:
                QTimer.singleShot(250, self.player.pause)
        if not was_seamless:
            self._deferred_meta_timer.start()

    def _on_deferred_meta_fire(self):
        item = self._pending_meta_item
        if item is None or item is not self.current_playing_item:
            return
        self._start_player_meta_fetch(item, need_desc=self._pending_meta_need_desc)
        is_local = bool(str(item.get("local_path") or "").strip())
        if not is_local:
            self._fetch_related_for_item(item)
            if not LOW_END_PC and not self._available_qualities and self._qualities_worker is None:
                self._start_qualities_fetch(item)
        else:
            self._ensure_endless_queue(force=False)
        self._prefetch_neighbors()

    def toggle_play_pause(self):
        if not self.player:
            return
        if self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self.player.pause()
            return
        if self.resolve_worker is not None and self.resolve_worker.isRunning():
            return
        if self.player.source().isValid():
            dur_ms = int(self.seek_slider.maximum() or 0)
            cur_ms = int(self.seek_slider.value() or 0)
            if (
                self.player.playbackState() == QMediaPlayer.PlaybackState.StoppedState
                and dur_ms > 0
                and cur_ms >= max(0, dur_ms - 1000)
            ):
                self.player.setPosition(0)
                self.seek_slider.setValue(0)
                self.time_cur_lbl.setText("0:00")
            self.player.play()
            return
        if self.current_playing_item is not None:
            self.play_item(self.current_playing_item, from_list=False)
            return
        if self.current_items:
            self.play_item(self.current_items[0], from_list=True)

    def play_next(self, auto_advance: bool = False):
        if not self.queue:
            if self.autoplay_enabled:
                self._start_automix_radio(
                    mode="autoplay" if self.current_playing_item else "daily",
                    seed_item=self.current_playing_item,
                    mode_label="Radio infinita",
                    play_immediately=True,
                )
            return
        if self.shuffle_enabled and len(self.queue) > 1:
            candidates = [i for i in range(len(self.queue)) if i != self.queue_index]
            self.queue_index = random.choice(candidates)
            self.play_item(self.queue[self.queue_index], from_list=False)
            self._ensure_endless_queue(force=False)
            return
        if self.queue_index + 1 < len(self.queue):
            self.queue_index += 1
            self.play_item(self.queue[self.queue_index], from_list=False)
            self._ensure_endless_queue(force=False)
            return
        if self.autoplay_enabled:
            if self.related_items:
                added = self._append_unique_to_queue(self.related_items, limit=14)
                if added > 0 and self.queue_index + 1 < len(self.queue):
                    self.queue_index += 1
                    self.play_item(self.queue[self.queue_index], from_list=False)
                    return
            self._start_automix_radio(
                mode="autoplay",
                seed_item=self.current_playing_item,
                mode_label="Radio infinita",
                play_immediately=True,
            )
            return
        if not auto_advance and len(self.queue) > 1:
            self.queue_index = 0
            self.play_item(self.queue[self.queue_index], from_list=False)

    def play_prev(self):
        if not self.queue:
            return
        self.queue_index = (self.queue_index - 1) % len(self.queue)
        self.play_item(self.queue[self.queue_index], from_list=False)

    def toggle_shuffle(self):
        self.shuffle_enabled = not self.shuffle_enabled
        fg = self.palette["primary"] if self.shuffle_enabled else "#FFFFFF"
        self.p_shuffle_btn.setIcon(make_icon("shuffle", fg, 18))
        self.p_shuffle_btn.setProperty("active", "true" if self.shuffle_enabled else "false")
        self.p_shuffle_btn.style().unpolish(self.p_shuffle_btn)
        self.p_shuffle_btn.style().polish(self.p_shuffle_btn)

    def toggle_repeat(self):
        self.repeat_enabled = not self.repeat_enabled
        fg = self.palette["primary"] if self.repeat_enabled else "#FFFFFF"
        self.p_repeat_btn.setIcon(make_icon("repeat", fg, 18))
        self.p_repeat_btn.setProperty("active", "true" if self.repeat_enabled else "false")
        self.p_repeat_btn.style().unpolish(self.p_repeat_btn)
        self.p_repeat_btn.style().polish(self.p_repeat_btn)

    def _finalize_fullscreen_layout(self):
        self._update_video_stage_height()
        self._sync_inline_video_geometry()
        if isinstance(self.video_widget, VlcVideoWidget):
            self.video_widget._apply_fit_and_mask()
        self._last_overlay_cursor = QCursor.pos()
        self._sync_video_overlay(force_show_controls=True)

    def _apply_fullscreen_toggle_now(self):
        self._player_fullscreen = not self._player_fullscreen
        self._metrics_timer.stop()
        self._fs_single_click_timer.stop()
        self._hide_video_overlay()
        self._set_player_cursor_hidden(False)
        if self._player_fullscreen:
            ws = self.windowState()
            self._pre_fs_was_fullscreen = bool(ws & Qt.WindowState.WindowFullScreen)
            self._pre_fs_was_maximized = bool(ws & Qt.WindowState.WindowMaximized)
            self.main_stack.setCurrentWidget(self.player_page)
            self.mini_player_bar.hide()
            self.nav_rail.hide()
            self.top_bar.hide()
            self.queue_panel.hide()
            self.player_header_widget.hide()
            self.p_info_scroll.hide()
            self.dl_bar.hide()
            self.load_progress.hide()
            self.player_outer_layout.setContentsMargins(0, 0, 0, 0)
            self.player_outer_layout.setSpacing(0)
            self.player_body_layout.setSpacing(0)
            self.player_left_layout.setContentsMargins(0, 0, 0, 0)
            self.player_left_layout.setSpacing(0)
            fs_pal = self.player_page.palette()
            fs_pal.setColor(QPalette.ColorRole.Window, QColor("#000000"))
            self.player_page.setAutoFillBackground(True)
            self.player_page.setPalette(fs_pal)
            self._update_video_stage_height()
            if not self._pre_fs_was_fullscreen:
                self.showFullScreen()
            if isinstance(self.video_widget, VlcVideoWidget):
                self.video_widget.set_fullscreen_mode(True)
            elif VIDEO_WIDGET_AVAILABLE and isinstance(self.video_widget, FittedVideoContainer):
                self.video_widget.set_fullscreen_mode(True)
            elif isinstance(self.video_widget, RoundedVideoView):
                self.video_widget.set_fullscreen_mode(True)
            if not self._overlay_poll_timer.isActive():
                self._overlay_poll_timer.start()
        else:
            norm_pal = self.player_page.palette()
            norm_pal.setColor(QPalette.ColorRole.Window, QColor(self.palette["surface"]))
            self.player_page.setPalette(norm_pal)
            self.player_page.setAutoFillBackground(False)
            if self._pre_fs_was_fullscreen:
                self.showFullScreen()
            elif self._pre_fs_was_maximized:
                self.showMaximized()
            else:
                self.showNormal()
            self.nav_rail.show()
            self.top_bar.hide()
            self.queue_panel.show()
            self.player_header_widget.hide()
            self.p_info_scroll.show()
            self.player_outer_layout.setContentsMargins(18, 12, 18, 14)
            self.player_outer_layout.setSpacing(12)
            self.player_body_layout.setSpacing(16)
            self.player_left_layout.setContentsMargins(0, 0, 0, 0)
            self.player_left_layout.setSpacing(12)
            if isinstance(self.video_widget, VlcVideoWidget):
                self.video_widget.set_fullscreen_mode(False)
            elif VIDEO_WIDGET_AVAILABLE and isinstance(self.video_widget, FittedVideoContainer):
                self.video_widget.set_fullscreen_mode(False)
            elif isinstance(self.video_widget, RoundedVideoView):
                self.video_widget.set_fullscreen_mode(False)
            self._update_rail_active()
            self._update_video_stage_height()
        self.p_fs_btn.setIcon(make_icon("fullscreen_exit" if self._player_fullscreen else "fullscreen", "#FFFFFF", 20))

    def _on_fs_settle_done(self):
        self._fs_transitioning = False
        if not self.isVisible() or self.main_stack.currentWidget() != self.player_page:
            self._set_player_cursor_hidden(False)
            return
        self._finalize_fullscreen_layout()
        if not self._player_fullscreen:
            self._apply_responsive_metrics()

    def toggle_player_fullscreen(self):
        if self._fs_transitioning:
            return
        self._fs_transitioning = True
        self._metrics_timer.stop()
        self._fs_settle_timer.stop()
        self._hide_video_overlay()
        self._set_player_cursor_hidden(False)
        try:
            self._apply_fullscreen_toggle_now()
        finally:
            self._fs_settle_timer.start(80)

    def _on_seek_started(self):
        self._seeking = True

    def _on_seek_preview(self, pos_ms: int):
        self.time_cur_lbl.setText(_ms_to_clock(pos_ms))

    def _on_seek_committed(self, pos_ms: int):
        clamped = max(0, int(pos_ms))
        self._seek_target_ms = clamped
        self._seek_grace_until = time.monotonic() + 0.45
        self.seek_slider.setValue(clamped)
        self.time_cur_lbl.setText(_ms_to_clock(clamped))
        if self.player:
            self.player.setPosition(clamped)
        self._seeking = False

    def _on_seek_released(self):
        self._on_seek_committed(self.seek_slider.value())

    def _on_player_position(self, pos_ms: int):
        if pos_ms > 50 and self.loading_stage.isVisible():
            self._reveal_video_stage()
        if self._seeking:
            return
        if time.monotonic() < self._seek_grace_until and abs(pos_ms - self._seek_target_ms) > 2000:
            return
        if pos_ms > 0:
            self._last_known_good_pos_ms = int(pos_ms)
        self.seek_slider.setValue(pos_ms)
        txt = _ms_to_clock(pos_ms)
        if self.time_cur_lbl.text() != txt:
            self.time_cur_lbl.setText(txt)
        if hasattr(self, "pip_window"):
            self.pip_window.set_position(pos_ms)

    def _on_player_duration(self, dur_ms: int):
        if dur_ms > 0:
            self.seek_slider.setRange(0, dur_ms)
            self.time_tot_lbl.setText(_ms_to_clock(dur_ms))
            if hasattr(self, "pip_window"):
                self.pip_window.set_duration(dur_ms)
            if (
                self._non_vlc_pending_resume_ms > 400
                and self.player is not None
                and not isinstance(self.player, VlcMediaPlayer)
                and self._non_vlc_resume_attempts < 3
            ):
                target_ms = min(int(self._non_vlc_pending_resume_ms), max(0, int(dur_ms) - 1000))
                self._non_vlc_pending_resume_ms = 0
                self._non_vlc_resume_attempts += 1
                QTimer.singleShot(120, lambda t=target_ms: self.player.setPosition(t) if self.player else None)
        elif self.current_playing_item:
            if self.current_playing_item.get("is_live"):
                self.seek_slider.setRange(0, 0)
                self.time_tot_lbl.setText("EN VIVO")
            else:
                dur_hint = int(self.current_playing_item.get("duration") or 0) * 1000
                self.seek_slider.setRange(0, 0)
                self.time_tot_lbl.setText(_ms_to_clock(dur_hint) if dur_hint > 0 else "0:00")
                if hasattr(self, "pip_window"):
                    self.pip_window.set_duration(dur_hint)
        else:
            self.seek_slider.setRange(0, 0)
            self.time_tot_lbl.setText("0:00")
            if hasattr(self, "pip_window"):
                self.pip_window.set_duration(0)

    def _on_player_state(self, state):
        if os.name == "nt" and state == QMediaPlayer.PlaybackState.PlayingState:
            QTimer.singleShot(1500, self._clear_media_guard_if_playing)
        self._update_play_icons()

    def _clear_media_guard_if_playing(self):
        if os.name == "nt" and self.player is not None:
            if self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
                _set_qt_media_guard(pending=False)

    def _on_media_status(self, status):
        if os.name == "nt" and status in (
            QMediaPlayer.MediaStatus.BufferedMedia,
            QMediaPlayer.MediaStatus.LoadedMedia,
        ):
            _set_qt_media_guard(pending=False)
        if status == QMediaPlayer.MediaStatus.EndOfMedia:
            if self.repeat_enabled and self.player:
                if isinstance(self.player, VlcMediaPlayer):
                    self.player._pending_resume_ms = 0
                    self.player.play()
                else:
                    self.player.setPosition(0)
                    self.player.play()
                return
            if self.autoplay_enabled or (
                self.queue and ((self.shuffle_enabled and len(self.queue) > 1) or (self.queue_index + 1 < len(self.queue)))
            ):
                self.play_next(auto_advance=True)
                return
            self._update_play_icons()
            self._sync_video_overlay(force_show_controls=True)

    def _retry_stream_safe_fallback(self):
        item = self.current_playing_item
        if item is None:
            return
        self._stream_fallback_used = True
        resume_ms = self._get_exact_playback_ms()
        self._pending_resume_ms = resume_ms
        self._seamless_switch_in_flight = False
        self._detach_resolve_worker()
        self._play_request_id += 1
        req_id = self._play_request_id
        q_cur = self._effective_quality_mode()
        safe_q = "1080p" if any(k in q_cur for k in ("2160", "4k", "1440", "2k")) else q_cur
        print(f"[Niki] VLC fallo en {q_cur} -> reintentando en {safe_q} compatible (pos={resume_ms}ms)")
        if self.current_playing_kind == "video" and self.main_stack.currentWidget() == self.player_page:
            self._show_video_loading_stage(item, f"Reintentando en {safe_q.upper()}...")
        self.p_meta_lbl.setText(f"Reintentando reproducción en {safe_q.upper()}...")
        worker = ResolveStreamThread(
            item,
            self._ffmpeg_dir,
            quality_mode=safe_q,
            request_id=req_id,
            allow_slave_audio=False,
            parent=self,
        )
        worker.stream_ready.connect(self._on_stream_ready, Qt.ConnectionType.QueuedConnection)
        self.resolve_worker = worker
        worker.start()

    def _on_player_error(self, _err, err_str: str):
        self._loading_safety_timer.stop()
        if (
            isinstance(self.player, VlcMediaPlayer)
            and self.player._slave_audio_url
            and self.current_playing_item is not None
            and not self._stream_fallback_used
        ):
            self._retry_stream_safe_fallback()
            return
        if self.loading_stage.isVisible():
            self.loading_stage.stop_loading()
            self.loading_stage.hide()
        if self.current_playing_kind == "video" and self.video_widget is not None:
            self.audio_frame.hide()
            self.video_frame.show()
        else:
            self.video_frame.hide()
            self.audio_frame.show()
        self._update_video_stage_height()
        self._sync_video_overlay(force_show_controls=True)
        if os.name == "nt":
            _set_qt_media_guard(pending=False)
        if err_str:
            self.p_meta_lbl.setText(f"Error reproductor ({_ACTIVE_PLAYER_ENGINE}): {err_str[:85]}")

    def _update_play_icons(self):
        playing = self.player is not None and self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState
        icon_name = "pause" if playing else "play"
        self.p_play_btn.setIcon(make_icon(icon_name, "#FFFFFF", 24))
        self.mini_play_btn.setIcon(make_icon(icon_name, self.palette["on_primary"], 20))
        if hasattr(self, "pip_window"):
            self.pip_window.set_playing(playing)
        if hasattr(self, "video_overlay"):
            if not playing:
                self._overlay_hide_timer.stop()
                self.video_overlay.set_controls_visible(True)
            elif self._active_media_stage() is self.video_frame and not self._overlay_hide_timer.isActive():
                self._overlay_hide_timer.start()

    def toggle_mute(self):
        if not self.audio_output:
            return
        self.audio_output.setMuted(not self.audio_output.isMuted())
        self._update_mute_icon()

    def _on_volume_changed(self, value: int):
        self.config.data["volume"] = int(value)
        if self.audio_output:
            self.audio_output.setVolume(value / 100.0)
            if value > 0 and self.audio_output.isMuted():
                self.audio_output.setMuted(False)
                self._update_mute_icon()

    def _update_mute_icon(self):
        muted = self.audio_output is not None and self.audio_output.isMuted()
        color = "#FF8A80" if muted else "#FFFFFF"
        self.btn_mute.setIcon(make_icon("volume_off" if muted else "volume_up", color, 19))
        if hasattr(self, "pip_window"):
            self.pip_window.set_muted(muted)

    def _update_player_fav_icon(self):
        if self.current_playing_item and self.library.is_favorite(self.current_playing_item):
            self.p_fav_btn.setIcon(make_icon("heart", "#E53935", 19))
        else:
            self.p_fav_btn.setIcon(make_icon("heart_outline", self.palette["on_surface_variant"], 19))

    # ---- FAVORITOS, JSON, FUENTES, DESCARGAS ----

    def toggle_current_favorite(self):
        if self.current_playing_item:
            self.toggle_favorite(self.current_playing_item)

    def toggle_favorite(self, item: dict):
        is_fav = self.library.toggle_favorite(item)
        for card in self.current_cards:
            if card.item == item:
                card.set_favorite(is_fav)
        self._update_player_fav_icon()
        if self.active_section == "favorites" and self.main_stack.currentWidget() == self.feed_page:
            self._show_section("favorites")
        self._refresh_home_dashboard()

    def open_current_external(self):
        if not self.current_playing_item:
            return
        url = self.current_playing_item.get("url") or self.current_playing_item.get("stream_direct") or ""
        if url:
            QDesktopServices.openUrl(QUrl(url))

    def download_current_item(self):
        if self.current_playing_item:
            self.open_download_dialog(self.current_playing_item)

    def _compute_toast_slot(self, new_widget: QWidget) -> QPoint:
        screen = self.screen() or QApplication.primaryScreen()
        avail = screen.availableGeometry() if screen else self.geometry()
        existing_h = 0
        for c in self._floating_dl_cards:
            if c is not new_widget and not c._closing and not c._hidden_by_user:
                existing_h += c.height()
        for t in self._active_toasts:
            if t is not new_widget and not t._closing:
                existing_h += t.height()
        new_widget.adjustSize()
        x = avail.right() - new_widget.width() - 12
        y = max(avail.top() + 12, avail.bottom() - 12 - existing_h - new_widget.height())
        return QPoint(x, y)

    def _reposition_floating_dl_cards(self, animate: bool = False):
        screen = self.screen() or QApplication.primaryScreen()
        if screen is None:
            return
        avail = screen.availableGeometry()
        all_widgets: list = []
        for c in self._floating_dl_cards:
            if not c._closing and not c._hidden_by_user:
                all_widgets.append(c)
        for t in self._active_toasts:
            if not t._closing:
                all_widgets.append(t)
        if not all_widgets:
            return
        y_cursor = avail.bottom() - 12
        for w in reversed(all_widgets):
            w.adjustSize()
            x = avail.right() - w.width() - 12
            y_cursor -= w.height()
            target = QPoint(x, max(avail.top() + 12, y_cursor))
            w.raise_()
            w.move_smooth(target, animate=animate)

    def _show_mac_notification(
        self,
        ok: bool,
        title: str,
        subtitle: str,
        filepath: str,
        fallback_dir: Path,
        kind: str,
        thumb_url: str = "",
    ):
        thumb_pm = None
        if thumb_url:
            thumb_pm = self.thumb_cache.request(thumb_url, MediaCard.THUMB_W, MediaCard.THUMB_H)
        toast = MacDownloadNotification(
            ok=ok,
            title=title,
            subtitle=subtitle,
            filepath=filepath,
            fallback_dir=fallback_dir,
            kind=kind,
            thumb_pixmap=thumb_pm,
            palette=self.palette,
            parent=self,
        )
        toast.closed.connect(self._on_toast_closed)
        self._active_toasts.append(toast)
        target = self._compute_toast_slot(toast)
        toast.animate_in(target)

    def _on_toast_closed(self, toast: object):
        if toast in self._active_toasts:
            self._active_toasts.remove(toast)
        self._reposition_floating_dl_cards(animate=True)

    def _on_floating_card_dismissed(self, card: object):
        if card in self._floating_dl_cards:
            self._floating_dl_cards.remove(card)
        self._reposition_floating_dl_cards(animate=True)

    def _dismiss_worker_dl_card(self, worker: MediaDownloadThread):
        card = self._worker_dl_cards.pop(worker, None)
        if card is not None:
            card.dismiss()

    def open_download_dialog(self, item: dict):
        self._hide_video_overlay()
        dlg = DownloadDialog(item, self.palette, self.downloads_dir, self)
        if dlg.exec():
            target_dir = get_downloads_dir(dlg.chosen_mode)
            title = str(item.get("title") or "media")
            kind = "music" if dlg.chosen_mode == "audio" else "video"
            thumb_url = str(item.get("thumbnail") or "")
            thumb_pm = self.thumb_cache.request(thumb_url, MediaCard.THUMB_W, MediaCard.THUMB_H) if thumb_url else None

            worker = MediaDownloadThread(
                dlg.chosen_url,
                title,
                dlg.chosen_mode,
                target_dir,
                self,
                format_spec=dlg.chosen_format_spec,
                audio_codec=dlg.chosen_audio_codec,
                audio_quality=dlg.chosen_audio_quality,
                item_meta=item,
                cached_info=dlg.cached_raw_info,
            )
            fcard = FloatingDownloadCard(
                title=title,
                kind=kind,
                thumb_url=thumb_url,
                thumb_pixmap=thumb_pm,
                palette=self.palette,
                parent=self,
            )
            fcard.dismissed.connect(self._on_floating_card_dismissed)
            self._floating_dl_cards.append(fcard)
            self._worker_dl_cards[worker] = fcard

            target = self._compute_toast_slot(fcard)
            fcard.animate_in(target)
            self.dl_bar.hide()

            worker.progress_updated.connect(self._on_download_progress)
            worker.download_finished.connect(self._on_download_finished)
            worker.finished.connect(lambda w=worker: self._cleanup_download_worker(w))
            self.download_workers.append(worker)
            worker.start()

    def _cleanup_download_worker(self, worker: MediaDownloadThread):
        self._dismiss_worker_dl_card(worker)
        if worker in self.download_workers:
            self.download_workers.remove(worker)
        self.dl_bar.hide()
        worker.deleteLater()

    def _on_download_progress(self, pct: int, text: str):
        sender_worker = self.sender()
        if isinstance(sender_worker, MediaDownloadThread):
            card = self._worker_dl_cards.get(sender_worker)
            if card is not None:
                card.update_progress(pct, text)
                return
        if self._floating_dl_cards:
            self._floating_dl_cards[-1].update_progress(pct, text)

    def _on_download_finished(self, ok: bool, message: str, filepath: str):
        self.dl_bar.hide()
        sender_worker = self.sender()
        if isinstance(sender_worker, MediaDownloadThread):
            self._dismiss_worker_dl_card(sender_worker)
            meta = sender_worker.item_meta
            mode = sender_worker.mode
            target_dir = sender_worker.out_dir
            title = sender_worker.title
        else:
            meta = {}
            mode = "video"
            target_dir = self.video_downloads_dir
            title = Path(filepath).stem if filepath else "Descarga"

        kind = "music" if mode == "audio" else "video"
        thumb_url = str(meta.get("thumbnail") or "")
        folder_label = "Música/Niki" if mode == "audio" else "Videos/Niki"

        if ok:
            if filepath:
                self.downloads_index.record(filepath, meta, mode=mode)
            self._play_download_chime()
            self._show_mac_notification(
                ok=True,
                title=title,
                subtitle=f"Guardado en {folder_label}",
                filepath=filepath,
                fallback_dir=target_dir,
                kind=kind,
                thumb_url=thumb_url,
            )
            if self.active_section == "downloads":
                self._show_section("downloads")
            self._refresh_home_dashboard()
        else:
            self._show_mac_notification(
                ok=False,
                title=title,
                subtitle=message,
                filepath="",
                fallback_dir=target_dir,
                kind=kind,
                thumb_url=thumb_url,
            )

    def open_downloads_folder(self):
        target = self.music_downloads_dir if self._downloads_filter == "music" else self.video_downloads_dir
        target.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(target.resolve())))

    def open_json_inspector(self):
        self._hide_video_overlay()
        dlg = JsonInspectorDialog(self.current_payload, self.palette, self)
        dlg.import_requested.connect(self._load_imported_json)
        dlg.exec()

    def _load_imported_json(self, payload: dict):
        self.current_payload = payload
        self.current_items = payload.get("items") or []
        self._has_more = False
        self._next_offset = 0
        self._matched_channel = None
        self._channel_mode_url = ""
        self._channel_mode_name = ""
        self._update_channel_banner()
        self._update_load_more_btn()
        self.show_feed_page()
        self.title_lbl.setText(payload.get("platform_name") or "JSON Importado")
        self.subtitle_lbl.setText(f"{len(self.current_items)} resultados cargados desde JSON")
        self._render_cards()

    def open_add_source_dialog(self):
        self._hide_video_overlay()
        dlg = AddSourceDialog(self.palette, self)
        if dlg.exec() and dlg.result_source:
            self.config.data.setdefault("custom_sources", []).append(dlg.result_source)
            self.config.save()
            self._rebuild_rail()
            self._rebuild_source_combo()
            self._rebuild_home_sources()

    def set_download_sound(self, enabled: bool):
        self.config.data["download_sound"] = bool(enabled)
        self.config.save()

    def _play_download_chime(self):
        if bool(self.config.data.get("download_sound", True)):
            play_download_complete_midi(int(self.config.data.get("volume", 85)))

    def set_media_backend(self, backend: str):
        val = backend if backend in ("auto", "vlc", "pyav", "ffmpeg", "windows") else "auto"
        self.config.data["media_backend"] = val
        self.config.save()
        if os.name == "nt":
            _set_qt_media_guard(pending=False, reset_failures=True, force_pyav=(val == "pyav"))
        QMessageBox.information(
            self,
            "Motor actualizado",
            "Reinicia Niki para aplicar el cambio de motor de reproducción.",
        )

    def open_settings(self):
        self._hide_video_overlay()
        dlg = SettingsDialog(self.config, self.palette, self)
        dlg.theme_changed.connect(self.set_theme)
        dlg.accent_changed.connect(self.set_accent)
        dlg.limit_changed.connect(self.set_results_limit)
        dlg.stream_quality_changed.connect(self.set_stream_quality)
        dlg.media_backend_changed.connect(self.set_media_backend)
        dlg.download_sound_changed.connect(self.set_download_sound)
        dlg.clear_cache_requested.connect(self._clear_caches)
        dlg.open_deps_requested.connect(self.show_deps_page)
        dlg.exec()

    def _clear_caches(self):
        self._discover_cache.clear()
        self.thumb_cache.clear_memory()
        thumbs, jsons = clear_all_caches()
        gc.collect()
        QMessageBox.information(
            self,
            "Caché limpiada",
            f"Se eliminaron {thumbs} miniaturas y {jsons} archivos JSON en caché.",
        )

    def _rebuild_cards_debounced(self):
        cols = self._calc_feed_cols()
        if cols != self._last_grid_cols and self.current_items and self.main_stack.currentWidget() == self.feed_page:
            self._render_cards()

    def moveEvent(self, event):
        super().moveEvent(event)
        if not hasattr(self, "main_stack") or not hasattr(self, "player_page"):
            return
        if self.main_stack.currentWidget() == self.player_page:
            self._sync_video_overlay(force_show_controls=False)
        elif hasattr(self, "pip_window") and (self.pip_window.is_docked() or self.pip_window.is_inline_video_active()):
            self.pip_window.sync_docked_anchor()

    def hideEvent(self, event):
        self._hide_video_overlay()
        if hasattr(self, "pip_window") and (self.pip_window.is_docked() or self.pip_window.is_inline_video_active()):
            self.pip_window.hide_docked_inline_video()
            self.pip_window.hide()
        super().hideEvent(event)

    def changeEvent(self, event):
        super().changeEvent(event)
        if not hasattr(self, "main_stack") or not hasattr(self, "player_page"):
            return
        if event.type() == QEvent.Type.ActivationChange:
            if not self.isActiveWindow():
                if QApplication.activeModalWidget() is not None or QApplication.activeWindow() not in (self, getattr(self, "video_overlay", None)):
                    self._hide_video_overlay()
            elif self.main_stack.currentWidget() == self.player_page:
                QTimer.singleShot(0, lambda: self._sync_video_overlay(force_show_controls=False))
            return
        if event.type() != QEvent.Type.WindowStateChange:
            return
        if self.windowState() & Qt.WindowState.WindowMinimized:
            self._hide_video_overlay()
            self._set_player_cursor_hidden(False)
            if hasattr(self, "pip_window") and (self.pip_window.is_docked() or self.pip_window.is_inline_video_active()):
                self.pip_window.hide_docked_inline_video()
                self.pip_window.hide()
            return
        if not self.isVisible():
            return
        if self.main_stack.currentWidget() == self.player_page:
            if not self._fs_transitioning:
                self._fs_settle_timer.start(60)
        else:
            self._set_player_cursor_hidden(False)
            self._sync_pip_visibility()
            if self.current_items and self.main_stack.currentWidget() == self.feed_page:
                self._resize_timer.start(80)

    def _hook_screen_signals(self):
        if self._screen_signals_hooked:
            return
        wh = self.windowHandle()
        if wh is None:
            return
        try:
            wh.screenChanged.connect(self._on_screen_changed)
            scr = wh.screen()
            if scr is not None:
                scr.logicalDotsPerInchChanged.connect(lambda _dpi: self._metrics_timer.start(65))
            self._screen_signals_hooked = True
        except Exception:
            pass

    def _on_screen_changed(self, screen):
        try:
            if screen is not None:
                screen.logicalDotsPerInchChanged.connect(lambda _dpi: self._metrics_timer.start(65))
        except Exception:
            pass
        self._metrics_timer.start(65)

    def _apply_responsive_metrics(self):
        if not hasattr(self, "nav_rail"):
            return
        if self._player_fullscreen or (self.windowState() & Qt.WindowState.WindowMinimized):
            return
        m = self._current_metrics()
        # Navigation rail & buttons
        rw = m.rail_width
        if self.nav_rail.width() != rw:
            self.nav_rail.setFixedWidth(rw)
        for btn in self.rail_buttons.values():
            btn.set_compact(not m.show_rail_labels, width=max(48, rw - 4))
        badge_sz = 36 if m.is_tiny else m.px(46, 40, 54)
        if self.brand_badge.width() != badge_sz:
            self.brand_badge.setFixedSize(badge_sz, badge_sz)
            self.brand_badge.setPixmap(load_niki_brand_logo(badge_sz, self.palette["primary"]))
        # Top bar & mini player heights
        self.top_bar.setFixedHeight(m.top_bar_height)
        self.mini_player_bar.setFixedHeight(m.mini_player_height)
        self.btn_json.setVisible(not m.is_tiny)
        self.source_combo.setMinimumWidth(96 if m.is_tiny else (120 if m.is_compact else 145))
        # Update home grids if column counts changed
        self._relayout_home_stats()
        if m.home_source_cols != self._last_home_source_cols:
            self._rebuild_home_sources()
        if m.home_mood_cols != self._last_home_mood_cols:
            self._rebuild_home_moods()
        if m.home_recent_cols != self._last_home_recent_cols:
            self._refresh_home_dashboard()
        # Re-scale stylesheet only on major viewport changes to avoid font glitches
        if abs(m.scale - self._current_scale) >= 0.14:
            self._current_scale = m.scale
            self.setStyleSheet(build_stylesheet(self.palette, self._current_scale))
        # Update player layout and overlay
        if self.main_stack.currentWidget() == self.player_page:
            self._update_video_stage_height()
            self._sync_video_overlay(force_show_controls=False)

    def showEvent(self, event):
        super().showEvent(event)
        self._hook_screen_signals()
        self._metrics_timer.start(40)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if not hasattr(self, "main_stack") or not hasattr(self, "player_page"):
            return
        self._reposition_floating_dl_cards(animate=False)
        if self._player_fullscreen:
            if self.main_stack.currentWidget() == self.player_page:
                self._update_video_stage_height()
                if not self._fs_transitioning:
                    self._sync_video_overlay(force_show_controls=False)
            return
        self._metrics_timer.start(90)
        if self.main_stack.currentWidget() == self.player_page:
            self._update_video_stage_height()
            self._sync_video_overlay(force_show_controls=False)
        if self.main_stack.currentWidget() == self.feed_page and hasattr(self, "channel_hero") and self.channel_hero.isVisible():
            self.channel_hero.adapt_width(self.width())
        if hasattr(self, "pip_window") and (self.pip_window.is_inline_video_active() or (self.pip_window.is_docked() and self.pip_window.isVisible())):
            self.pip_window.sync_docked_anchor()
        if self.current_items and self.main_stack.currentWidget() == self.feed_page:
            self._resize_timer.start(100)

    def closeEvent(self, event):
        if self.download_workers:
            reply = QMessageBox.question(
                self,
                "Descargas en curso",
                "Hay una descarga en progreso. ¿Seguro que deseas cerrar Niki?",
            )
            if reply != QMessageBox.StandardButton.Yes:
                event.ignore()
                return

        for tmr_name in (
            "_overlay_poll_timer",
            "_overlay_hide_timer",
            "_comments_delay_timer",
            "_deferred_meta_timer",
            "_home_clock_timer",
            "_card_batch_timer",
            "_resize_timer",
            "_metrics_timer",
            "_pip_quality_timer",
            "_home_refresh_timer",
            "_lazy_thumb_timer",
            "_loading_safety_timer",
            "_fs_settle_timer",
            "_fs_single_click_timer",
        ):
            tmr = getattr(self, tmr_name, None)
            if tmr is not None:
                tmr.stop()

        info_anim = getattr(self, "_info_scroll_anim", None)
        if info_anim is not None:
            info_anim.stop()
        if hasattr(self, "loading_stage"):
            self.loading_stage.stop_loading()
        self._set_player_cursor_hidden(False)
        if hasattr(self, "video_overlay"):
            try:
                self.video_overlay.hide()
                self.video_overlay.deleteLater()
            except Exception:
                pass

        for fcard in list(self._floating_dl_cards):
            try:
                fcard.hide()
                fcard.deleteLater()
            except Exception:
                pass
        self._floating_dl_cards.clear()
        self._worker_dl_cards.clear()
        for toast in list(self._active_toasts):
            try:
                toast.hide()
                toast.deleteLater()
            except Exception:
                pass
        self._active_toasts.clear()

        shutdown_media_network()

        self._dock_video_back_to_player()
        if hasattr(self, "pip_window"):
            try:
                self.pip_window.hide()
                self.pip_window.deleteLater()
            except Exception:
                pass
        self._detach_banner_hd_worker()
        self._detach_channel_hero_worker()
        self._detach_home_profiles_worker()
        self._detach_meta_worker()
        self._detach_qualities_worker()
        self._detach_comments_worker()
        self._detach_search_worker()
        self._detach_channel_worker()
        self._detach_related_worker()
        self._detach_automix_worker()
        self._detach_resolve_worker()

        pl_worker = getattr(self, "_playlist_play_worker", None)
        self._playlist_play_worker = None
        if pl_worker is not None:
            self._retire_worker(pl_worker, pl_worker.finished_channel, self._on_playlist_play_loaded, self._pending_channel_workers)

        deps_w = getattr(self, "_deps_worker", None)
        if deps_w is not None and deps_w.isRunning():
            deps_w.requestInterruption()
            deps_w.wait(400)

        self.config.save()
        self.hide()
        QApplication.processEvents()
        if os.name == "nt":
            _set_qt_media_guard(pending=False)
        if self.player:
            if isinstance(self.player, VlcMediaPlayer):
                self.player.shutdown()
            else:
                self.player.stop()
                self.player.setSource(QUrl())

        self.thumb_cache.shutdown()

        all_pending = (
            list(self._pending_search_workers)
            + list(self._pending_channel_workers)
            + list(self._pending_related_workers)
            + list(self._pending_automix_workers)
            + list(self._pending_resolve_workers)
            + list(self._pending_meta_workers)
            + list(self._pending_qualities_workers)
            + list(self._pending_comments_workers)
            + list(self._pending_home_profile_workers)
            + list(self._pending_channel_hero_workers)
            + list(self._pending_banner_workers)
            + list(_PENDING_FORMAT_WORKERS)
            + list(self.download_workers)
        )
        for w in all_pending:
            try:
                w.requestInterruption()
                w.setParent(None)
            except Exception:
                pass
        deadline = time.monotonic() + 0.35
        for w in all_pending:
            remain_ms = int((deadline - time.monotonic()) * 1000)
            if remain_ms <= 0:
                break
            try:
                if w.isRunning():
                    w.wait(remain_ms)
            except Exception:
                pass

        self._thumb_waiters.clear()
        self._discover_cache.clear()
        self._video_desc_cache.clear()
        self._video_comments_cache.clear()
        self.current_items.clear()
        self.related_items.clear()
        self.queue.clear()
        super().closeEvent(event)


def main():
    set_windows_app_user_model_id()
    try:
        QGuiApplication.setHighDpiScaleFactorRoundingPolicy(
            Qt.HighDpiScaleFactorRoundingPolicy.RoundPreferFloor
        )
    except Exception:
        pass
    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    app.setApplicationName("Niki")
    app.setApplicationDisplayName("Niki")
    icon = load_niki_window_icon()
    app.setWindowIcon(icon)
    window = MainWindow()
    window.setWindowIcon(icon)
    window.show()
    exit_code = app.exec()
    try:
        sys.stdout.flush()
        sys.stderr.flush()
    except Exception:
        pass
    os._exit(int(exit_code or 0))


if __name__ == "__main__":
    main()
