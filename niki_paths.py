"""Centralized runtime paths, migration, logging, SSL, and Windows helpers for Niki.

All persistent state lives under %APPDATA%\\niki\\ (never next to the executable
and never in legacy ~/.mediahub_m3 once migrated).
"""

from __future__ import annotations

import atexit
import ctypes
import logging
import os
import shutil
import ssl
import subprocess
import sys
import threading
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

APP_NAME = "Niki"
APP_USER_MODEL_ID = "Niki.MediaPlayer.Portable"

_ENV_CONFIGURED = False
_MIGRATION_DONE = False
_DIRS_READY = False
_LOGGER: logging.Logger | None = None
_LOG_FILE_HANDLE = None
_DLL_DIR_HANDLES: list = []
_SSL_CONTEXT: ssl.SSLContext | None = None
_SSL_CONTEXT_LOCK = threading.Lock()


def is_frozen() -> bool:
    """Return True when running from a PyInstaller-frozen executable."""
    return bool(getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"))


def resource_path(rel_path: str) -> Path:
    """Resolve a bundled resource path in both development and frozen modes."""
    if is_frozen():
        meipass = getattr(sys, "_MEIPASS", None)
        base = Path(meipass) if meipass else Path(sys.executable).resolve().parent
    else:
        base = Path(__file__).resolve().parent
    return base / rel_path


def get_niki_appdata_dir() -> Path:
    """Resolve Niki's root data directory (%APPDATA%\\niki on Windows)."""
    if os.name == "nt":
        raw = os.environ.get("APPDATA", "").strip()
        if raw:
            return Path(raw) / "niki"
        return Path.home() / "AppData" / "Roaming" / "niki"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "niki"
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    if xdg:
        return Path(xdg) / "niki"
    return Path.home() / ".config" / "niki"


# Root & structured subdirectories
APP_DIR = get_niki_appdata_dir()
CONFIG_DIR = APP_DIR / "config"
DATA_DIR = APP_DIR / "data"
CACHE_DIR = APP_DIR / "cache"
BIN_DIR = APP_DIR / "bin"
TMP_DIR = APP_DIR / "tmp"
LOGS_DIR = APP_DIR / "logs"

# Config files
CONFIG_FILE = CONFIG_DIR / "config.json"
QT_MEDIA_GUARD_FILE = CONFIG_DIR / "qt_media_guard.json"
TOOLS_STATE_FILE = CONFIG_DIR / "tools_state.json"

# Data files
LIBRARY_FILE = DATA_DIR / "library.json"
DOWNLOADS_INDEX_FILE = DATA_DIR / "downloads_index.json"

# Cache directories & assets
THUMBS_DIR = CACHE_DIR / "thumbs"
SEARCH_CACHE_DIR = CACHE_DIR / "search_cache"
CHANNEL_CACHE_DIR = CACHE_DIR / "channel_cache"
YTDLP_CACHE_DIR = CACHE_DIR / "ytdlp_cache"
CHIME_WAV_FILE = CACHE_DIR / "chime_done.wav"

# External portable binaries
FFMPEG_BIN_DIR = BIN_DIR
VLC_PORTABLE_DIR = BIN_DIR / "vlc"

# Temporary working files
STREAM_TMP_DIR = TMP_DIR / "stream_tmp"

# Rotating log file
LOG_FILE = LOGS_DIR / "niki.log"

# Legacy directory for silent migration
LEGACY_MEDIAHUB_DIR = Path.home() / ".mediahub_m3"


def ensure_niki_dirs() -> None:
    """Ensure all %APPDATA%\\niki subdirectories exist."""
    global _DIRS_READY
    if _DIRS_READY:
        return
    for d in (
        APP_DIR,
        CONFIG_DIR,
        DATA_DIR,
        CACHE_DIR,
        BIN_DIR,
        TMP_DIR,
        LOGS_DIR,
        THUMBS_DIR,
        SEARCH_CACHE_DIR,
        CHANNEL_CACHE_DIR,
        YTDLP_CACHE_DIR,
        STREAM_TMP_DIR,
    ):
        try:
            d.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
    _DIRS_READY = True


def _copy_if_newer(src: Path, dst: Path) -> bool:
    """Atomically copy src -> dst only if dst does not exist or src is newer."""
    try:
        if not src.is_file():
            return False
        if dst.exists():
            try:
                if src.stat().st_mtime <= dst.stat().st_mtime:
                    return False
            except OSError:
                return False
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_name(f".{dst.name}.{os.getpid()}.mig.tmp")
        shutil.copy2(src, tmp)
        os.replace(tmp, dst)
        return True
    except Exception:
        try:
            tmp = dst.with_name(f".{dst.name}.{os.getpid()}.mig.tmp")
            if tmp.exists():
                tmp.unlink(missing_ok=True)
        except Exception:
            pass
        return False


def _migrate_dir_contents(src_dir: Path, dst_dir: Path) -> int:
    migrated = 0
    if not src_dir.is_dir():
        return 0
    try:
        for item in src_dir.iterdir():
            if item.is_file():
                if _copy_if_newer(item, dst_dir / item.name):
                    migrated += 1
            elif item.is_dir():
                migrated += _migrate_dir_contents(item, dst_dir / item.name)
    except Exception:
        pass
    return migrated


def migrate_legacy_mediahub_data() -> int:
    """Silently and atomically migrate ~/.mediahub_m3 -> %APPDATA%\\niki."""
    global _MIGRATION_DONE
    if _MIGRATION_DONE:
        return 0
    _MIGRATION_DONE = True
    ensure_niki_dirs()

    legacy = LEGACY_MEDIAHUB_DIR
    if not legacy.is_dir():
        return 0

    try:
        if legacy.resolve() == APP_DIR.resolve():
            return 0
    except OSError:
        return 0

    count = 0
    file_map = (
        (legacy / "config.json", CONFIG_FILE),
        (legacy / "qt_media_guard.json", QT_MEDIA_GUARD_FILE),
        (legacy / "tools_state.json", TOOLS_STATE_FILE),
        (legacy / "library.json", LIBRARY_FILE),
        (legacy / "downloads_index.json", DOWNLOADS_INDEX_FILE),
        (legacy / "chime_done.wav", CHIME_WAV_FILE),
    )
    for src, dst in file_map:
        if _copy_if_newer(src, dst):
            count += 1

    dir_map = (
        (legacy / "thumbs", THUMBS_DIR),
        (legacy / "search_cache", SEARCH_CACHE_DIR),
        (legacy / "channel_cache", CHANNEL_CACHE_DIR),
        (legacy / "ytdlp_cache", YTDLP_CACHE_DIR),
        (legacy / "bin", BIN_DIR),
        (legacy / "vlc", VLC_PORTABLE_DIR),
    )
    for src_d, dst_d in dir_map:
        if src_d.is_dir():
            count += _migrate_dir_contents(src_d, dst_d)

    if count and _LOGGER is not None:
        _LOGGER.info("Migrated %d legacy files from %s to %s", count, legacy, APP_DIR)
    return count


def cleanup_old_tmp_files(max_age_hours: int = 24) -> int:
    """Remove stale temporary files from %APPDATA%\\niki\\tmp."""
    removed = 0
    cutoff = time.time() - (max_age_hours * 3600)
    try:
        if not TMP_DIR.is_dir():
            return 0
        for root_dir in (TMP_DIR, STREAM_TMP_DIR):
            if not root_dir.is_dir():
                continue
            for item in list(root_dir.iterdir()):
                try:
                    if item.is_file() and item.stat().st_mtime < cutoff:
                        item.unlink(missing_ok=True)
                        removed += 1
                    elif item.is_dir() and item != STREAM_TMP_DIR and item.stat().st_mtime < cutoff:
                        shutil.rmtree(item, ignore_errors=True)
                        removed += 1
                except OSError:
                    pass
    except OSError:
        pass
    return removed


def prepend_env_path(folder: Path) -> None:
    """Prepend a directory to process PATH if it exists and is not already present."""
    try:
        if not folder.exists():
            return
        target = str(folder)
        norm_target = os.path.normcase(os.path.normpath(target))
        current = os.environ.get("PATH", "")
        parts = [p for p in current.split(os.pathsep) if p]
        if not any(os.path.normcase(os.path.normpath(p)) == norm_target for p in parts):
            os.environ["PATH"] = target + (os.pathsep + current if current else "")
    except Exception:
        pass


def add_windows_dll_directory(folder: Path) -> None:
    """Safely register a DLL search directory on Windows 10/11 (Python 3.8+)."""
    if os.name != "nt" or not hasattr(os, "add_dll_directory"):
        return
    try:
        if folder.is_dir():
            _DLL_DIR_HANDLES.append(os.add_dll_directory(str(folder)))
    except Exception:
        pass


def get_ssl_context() -> ssl.SSLContext | None:
    """Return an SSLContext backed by certifi CA bundle (crucial on fresh Windows LTSC)."""
    global _SSL_CONTEXT
    with _SSL_CONTEXT_LOCK:
        if _SSL_CONTEXT is not None:
            return _SSL_CONTEXT
        try:
            import certifi

            ca_path = certifi.where()
            if ca_path and Path(ca_path).is_file():
                _SSL_CONTEXT = ssl.create_default_context(cafile=ca_path)
                return _SSL_CONTEXT
        except Exception:
            pass
        try:
            _SSL_CONTEXT = ssl.create_default_context()
            return _SSL_CONTEXT
        except Exception:
            return None


def win_silent_subprocess_kwargs(low_priority: bool = False) -> dict:
    """Return subprocess kwargs that suppress CMD console flashes on Windows."""
    if os.name != "nt":
        return {}
    kwargs: dict = {}
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    if low_priority:
        flags |= 0x00004000  # BELOW_NORMAL_PRIORITY_CLASS
    kwargs["creationflags"] = flags
    try:
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = getattr(subprocess, "SW_HIDE", 0)
        kwargs["startupinfo"] = si
    except Exception:
        pass
    return kwargs


def set_windows_app_user_model_id(app_id: str = APP_USER_MODEL_ID) -> None:
    """Set Windows AppUserModelID for proper taskbar icon & grouping."""
    if os.name != "nt":
        return
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(str(app_id))
    except Exception:
        pass


class _SafeLogStream:
    """Fallback stream writing to the rotating logger (used when stdout/stderr is None)."""

    encoding = "utf-8"
    errors = "replace"

    def __init__(self, logger: logging.Logger, level: int = logging.INFO):
        self._logger = logger
        self._level = level
        self._buf = ""

    def write(self, data: str) -> int:
        if not data:
            return 0
        if isinstance(data, (bytes, bytearray)):
            data = data.decode("utf-8", errors="replace")
        self._buf += str(data)
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            text = line.rstrip("\r")
            if text:
                try:
                    self._logger.log(self._level, text)
                except Exception:
                    pass
        return len(data)

    def flush(self) -> None:
        if self._buf.strip():
            try:
                self._logger.log(self._level, self._buf.strip())
            except Exception:
                pass
        self._buf = ""

    def isatty(self) -> bool:
        return False

    def writable(self) -> bool:
        return True


def get_logger() -> logging.Logger:
    """Return Niki's rotating file logger (%APPDATA%\\niki\\logs\\niki.log)."""
    global _LOGGER
    if _LOGGER is not None:
        return _LOGGER
    ensure_niki_dirs()
    logger = logging.getLogger("niki")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    if not logger.handlers:
        try:
            handler = RotatingFileHandler(
                str(LOG_FILE),
                maxBytes=1_048_576,
                backupCount=3,
                encoding="utf-8",
                delay=True,
            )
            handler.setFormatter(
                logging.Formatter("%(asctime)s [%(levelname)s] %(threadName)s: %(message)s")
            )
            logger.addHandler(handler)
        except Exception:
            logger.addHandler(logging.NullHandler())
    _LOGGER = logger
    return logger


def _install_exception_hooks(logger: logging.Logger) -> None:
    def _sys_hook(exc_type, exc_value, exc_tb):
        try:
            logger.error("Unhandled exception", exc_info=(exc_type, exc_value, exc_tb))
        except Exception:
            pass

    def _thread_hook(args):
        try:
            logger.error(
                "Unhandled thread exception in %s",
                getattr(args.thread, "name", "unknown"),
                exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
            )
        except Exception:
            pass

    sys.excepthook = _sys_hook
    if hasattr(threading, "excepthook"):
        threading.excepthook = _thread_hook


def _configure_certifi() -> None:
    try:
        import certifi

        ca_file = certifi.where()
        if ca_file and Path(ca_file).is_file():
            os.environ.setdefault("SSL_CERT_FILE", ca_file)
            os.environ.setdefault("REQUESTS_CA_BUNDLE", ca_file)
            os.environ.setdefault("CURL_CA_BUNDLE", ca_file)
    except Exception:
        pass


def configure_runtime_env() -> logging.Logger:
    """Initialize all runtime paths, migration, logging, SSL, DLL search paths, and hooks."""
    global _ENV_CONFIGURED
    ensure_niki_dirs()
    logger = get_logger()
    if _ENV_CONFIGURED:
        return logger
    _ENV_CONFIGURED = True

    # Redirect missing stdio streams under PyInstaller --noconsole
    if sys.stdout is None:
        sys.stdout = _SafeLogStream(logger, logging.INFO)  # type: ignore[assignment]
    if sys.stderr is None:
        sys.stderr = _SafeLogStream(logger, logging.ERROR)  # type: ignore[assignment]

    _install_exception_hooks(logger)
    _configure_certifi()
    migrate_legacy_mediahub_data()
    cleanup_old_tmp_files(max_age_hours=24)
    if STREAM_TMP_DIR.is_dir():
        for orphan in list(STREAM_TMP_DIR.iterdir()):
            try:
                if orphan.is_file():
                    orphan.unlink(missing_ok=True)
            except OSError:
                pass

    # Expose portable binaries & optional portable libVLC to child processes & DLL loader
    prepend_env_path(BIN_DIR)
    add_windows_dll_directory(BIN_DIR)
    if VLC_PORTABLE_DIR.is_dir():
        prepend_env_path(VLC_PORTABLE_DIR)
        add_windows_dll_directory(VLC_PORTABLE_DIR)
        vlc_plugins = VLC_PORTABLE_DIR / "plugins"
        if vlc_plugins.is_dir():
            os.environ.setdefault("VLC_PLUGIN_PATH", str(vlc_plugins))

    set_windows_app_user_model_id(APP_USER_MODEL_ID)

    logger.info(
        "Niki starting | frozen=%s | app_dir=%s | os=%s | py=%s",
        is_frozen(),
        APP_DIR,
        sys.platform,
        sys.version.split()[0],
    )

    def _on_exit():
        try:
            logger.info("Niki exiting cleanly.")
            for h in list(logger.handlers):
                try:
                    h.flush()
                except Exception:
                    pass
        except Exception:
            pass

    atexit.register(_on_exit)
    return logger
