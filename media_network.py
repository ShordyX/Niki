import ctypes
import datetime
import gzip
import hashlib
import html
import importlib
import importlib.util
import json
import math
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from PyQt6.QtCore import QObject, QRunnable, QThreadPool, Qt, pyqtSignal
from PyQt6.QtGui import QPixmap

from niki_paths import (
    APP_DIR,
    CHANNEL_CACHE_DIR,
    CONFIG_FILE,
    FFMPEG_BIN_DIR,
    LIBRARY_FILE,
    SEARCH_CACHE_DIR,
    STREAM_TMP_DIR,
    THUMBS_DIR,
    YTDLP_CACHE_DIR,
    ensure_niki_dirs,
    get_ssl_context,
    is_frozen,
    migrate_legacy_mediahub_data,
    win_silent_subprocess_kwargs,
)

JSON_SCHEMA_VERSION = "mediahub.search.v1"
SEARCH_CACHE_TTL_SECONDS = 600
CHANNEL_CACHE_TTL_SECONDS = 86400
STREAM_CACHE_TTL_SECONDS = 900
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
MAX_THUMB_RAM_ITEMS = 64 if LOW_END_PC else 120
MAX_THUMB_DISK_FILES = 250 if LOW_END_PC else 500
MAX_SEARCH_CACHE_FILES = 20 if LOW_END_PC else 40
MAX_CHANNEL_CACHE_ITEMS = 40 if LOW_END_PC else 100
MAX_CHANNEL_CACHE_FILES = 60 if LOW_END_PC else 150
MAX_STREAM_CACHE_ITEMS = 16 if LOW_END_PC else 48
MAX_PREFETCH_QUEUE = 2 if LOW_END_PC else 10
PRUNE_EVERY_N_WRITES = 15

_CACHE_LOCK = threading.Lock()
_PRUNE_LOCK = threading.Lock()
_PRUNE_COUNTERS: dict[str, int] = {}
_CHANNEL_CACHE_LOCK = threading.Lock()
_CHANNEL_CACHE: OrderedDict[str, tuple[float, dict]] = OrderedDict()
_CHANNEL_INFLIGHT_EVENTS: dict[str, threading.Event] = {}
_STREAM_CACHE_LOCK = threading.Lock()
_STREAM_CACHE: OrderedDict[str, tuple[float, tuple[str, str, str]]] = OrderedDict()
_STREAM_INFLIGHT: set[str] = set()
_STREAM_INFLIGHT_EVENTS: dict[str, threading.Event] = {}
_STREAM_PAIR_CACHE_LOCK = threading.Lock()
_STREAM_PAIR_CACHE: OrderedDict[str, tuple[float, tuple[str, str, str, str, str]]] = OrderedDict()
_FORMATS_INFO_CACHE: OrderedDict[str, tuple[float, str, list[dict]]] = OrderedDict()
_QUALITIES_CACHE: OrderedDict[str, tuple[float, list[dict]]] = OrderedDict()
_PREFETCH_COND = threading.Condition()
_PREFETCH_QUEUE: OrderedDict[str, tuple[dict, str | None, str]] = OrderedDict()
_PREFETCH_WORKER: threading.Thread | None = None
_ACTIVE_REMUX_LOCK = threading.Lock()
_ACTIVE_REMUX_PROCS: set[subprocess.Popen] = set()
_FG_LOCK = threading.Lock()
_ACTIVE_FG_RESOLVES = 0
_YT_CLIENT_LOCK = threading.Lock()
_PREFERRED_YT_CLIENTS: list[str] | None = None
_PREFERRED_YT_FORCE_IPV4 = False
_YTDLP_UPDATE_LOCK = threading.Lock()
_YTDLP_AUTO_UPDATED = False
_YTDLP_LAST_UPDATE_TS = 0.0
_COOKIE_LOCK = threading.Lock()
_WORKING_COOKIE_BROWSER: str = ""
_FAILED_COOKIE_BROWSERS: set[str] = set()
_BOT_CACHE_LOCK = threading.Lock()
_BOT_BLOCK_CACHE: dict[str, tuple[float, str, str]] = {}
_BOT_BLOCK_TTL_SECONDS = 45.0
_YT_LOCAL = threading.local()
_SUPPORTED_COOKIE_BROWSERS = ("firefox", "edge", "chrome", "brave", "opera", "vivaldi", "chromium")
_SHUTTING_DOWN = False
_DIRS_READY = False
_YTDLP_READY = False

HTTP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    if os.name == "nt"
    else "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

DEFAULT_SOURCES = [
    {
        "id": "yt_music",
        "name": "YT Music",
        "full_name": "YouTube Music",
        "engine": "yt_music",
        "category": "Música",
        "color": "#FF0033",
        "icon": "music_note",
        "description": "Canciones, álbumes y audios oficiales vía JSON.",
        "custom": False,
    },
    {
        "id": "youtube",
        "name": "YouTube",
        "full_name": "YouTube",
        "engine": "youtube",
        "category": "Video",
        "color": "#FF0000",
        "icon": "play_circle",
        "description": "Videos, directos, covers y podcasts sin navegador.",
        "custom": False,
    },
    {
        "id": "deezer",
        "name": "Deezer",
        "full_name": "Deezer API",
        "engine": "deezer",
        "category": "Música",
        "color": "#A238FF",
        "icon": "disc",
        "description": "API JSON oficial ultrarrápida con carátulas HD y audio.",
        "custom": False,
    },
    {
        "id": "soundcloud",
        "name": "SoundCloud",
        "full_name": "SoundCloud",
        "engine": "soundcloud",
        "category": "Música",
        "color": "#FF5500",
        "icon": "graphic_eq",
        "description": "Remixes, pistas independientes y creadores.",
        "custom": False,
    },
    {
        "id": "itunes",
        "name": "iTunes",
        "full_name": "iTunes / Apple",
        "engine": "itunes",
        "category": "Música",
        "color": "#FA243C",
        "icon": "headphones",
        "description": "Catálogo JSON de Apple con portadas HD.",
        "custom": False,
    },
    {
        "id": "dailymotion",
        "name": "Dailymotion",
        "full_name": "Dailymotion",
        "engine": "dailymotion",
        "category": "Video",
        "color": "#0066DC",
        "icon": "movie",
        "description": "Videos públicos HD, noticias y canales vía API JSON.",
        "custom": False,
    },
    {
        "id": "radio",
        "name": "Radio",
        "full_name": "Radio en Vivo",
        "engine": "radio",
        "category": "Música",
        "color": "#00A896",
        "icon": "graphic_eq",
        "description": "Miles de emisoras mundiales en directo y gratis.",
        "custom": False,
    },
    {
        "id": "audius",
        "name": "Audius",
        "full_name": "Audius Music",
        "engine": "audius",
        "category": "Música",
        "color": "#CC0FE0",
        "icon": "music_note",
        "description": "Música independiente completa y sin anuncios.",
        "custom": False,
    },
    {
        "id": "mixcloud",
        "name": "Mixcloud",
        "full_name": "Mixcloud",
        "engine": "mixcloud",
        "category": "Música",
        "color": "#5000FF",
        "icon": "disc",
        "description": "DJ sets, mixes largos y programas de radio.",
        "custom": False,
    },
    {
        "id": "archive",
        "name": "Archive",
        "full_name": "Internet Archive",
        "engine": "archive",
        "category": "Video",
        "color": "#455A64",
        "icon": "globe",
        "description": "Conciertos, películas y audio de dominio público.",
        "custom": False,
    },
    {
        "id": "peertube",
        "name": "PeerTube",
        "full_name": "PeerTube (Sepia)",
        "engine": "peertube",
        "category": "Video",
        "color": "#F1680D",
        "icon": "play_circle",
        "description": "Red abierta de video federado sin anuncios.",
        "custom": False,
    },
    {
        "id": "podcasts",
        "name": "Podcasts",
        "full_name": "Apple Podcasts",
        "engine": "podcasts",
        "category": "Música",
        "color": "#8E44AD",
        "icon": "headphones",
        "description": "Episodios completos en audio directo.",
        "custom": False,
    },
    {
        "id": "tiktok",
        "name": "TikTok",
        "full_name": "TikTok",
        "engine": "tiktok",
        "category": "Video",
        "color": "#FE2C55",
        "icon": "movie",
        "description": "Videos cortos, tendencias y creadores en HD sin anuncios.",
        "custom": False,
    },
]


def ensure_storage_dirs():
    global _DIRS_READY
    if _DIRS_READY:
        return
    ensure_niki_dirs()
    migrate_legacy_mediahub_data()
    _DIRS_READY = True


def _atomic_write_text(path: Path, text: str):
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _atomic_write_bytes(path: Path, data: bytes):
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


class _YtDlpSilentLogger:
    def debug(self, _msg: str):
        pass

    def info(self, _msg: str):
        pass

    def warning(self, _msg: str):
        pass

    def error(self, _msg: str):
        pass


def _read_cookie_config() -> tuple[str, str]:
    cookies_file = ""
    cookies_browser = "auto"
    try:
        if CONFIG_FILE.is_file():
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                cookies_file = str(data.get("cookies_file") or "").strip()
                raw_b = str(data.get("cookies_browser") or "auto").strip().lower()
                if raw_b in ("auto", "none", *_SUPPORTED_COOKIE_BROWSERS):
                    cookies_browser = raw_b
    except Exception:
        pass
    return cookies_file, cookies_browser


def get_ytdlp_cookies_file() -> Path | None:
    ensure_storage_dirs()
    cfg_file, _ = _read_cookie_config()
    candidates: list[Path] = []
    if cfg_file:
        candidates.append(Path(cfg_file).expanduser())
    candidates.append(APP_DIR / "cookies.txt")
    for cand in candidates:
        try:
            if cand.is_file() and cand.stat().st_size > 20:
                return cand
        except OSError:
            continue
    return None


def _get_cookies_signature() -> str:
    cfile = get_ytdlp_cookies_file()
    if cfile is not None:
        try:
            st = cfile.stat()
            return f"file:{cfile}:{st.st_mtime_ns}:{st.st_size}"
        except OSError:
            pass
    _, browser_pref = _read_cookie_config()
    with _COOKIE_LOCK:
        active_b = _WORKING_COOKIE_BROWSER
    return f"browser:{browser_pref}:{active_b}"


def _browser_profile_exists(browser: str) -> bool:
    if os.name == "nt":
        appdata = Path(os.environ.get("APPDATA", ""))
        localapp = Path(os.environ.get("LOCALAPPDATA", ""))
        checks = {
            "firefox": appdata / "Mozilla" / "Firefox" / "Profiles",
            "edge": localapp / "Microsoft" / "Edge" / "User Data",
            "chrome": localapp / "Google" / "Chrome" / "User Data",
            "brave": localapp / "BraveSoftware" / "Brave-Browser" / "User Data",
            "opera": appdata / "Opera Software" / "Opera Stable",
            "vivaldi": localapp / "Vivaldi" / "User Data",
            "chromium": localapp / "Chromium" / "User Data",
        }
        p = checks.get(browser)
        return bool(p and p.is_dir())
    home = Path.home()
    checks_nix = {
        "firefox": home / ".mozilla" / "firefox",
        "chrome": home / ".config" / "google-chrome",
        "chromium": home / ".config" / "chromium",
        "brave": home / ".config" / "BraveSoftware" / "Brave-Browser",
        "edge": home / ".config" / "microsoft-edge",
        "opera": home / ".config" / "opera",
        "vivaldi": home / ".config" / "vivaldi",
    }
    p = checks_nix.get(browser)
    return bool(p and p.is_dir())


def _get_cookie_browser_fallbacks() -> list[str]:
    _, browser_pref = _read_cookie_config()
    if browser_pref == "none":
        return []
    ordered: list[str] = []
    with _COOKIE_LOCK:
        working = _WORKING_COOKIE_BROWSER
        failed = set(_FAILED_COOKIE_BROWSERS)
    if browser_pref in _SUPPORTED_COOKIE_BROWSERS:
        ordered.append(browser_pref)
    if working and working not in ordered:
        ordered.append(working)
    for b in _SUPPORTED_COOKIE_BROWSERS:
        if b not in ordered:
            ordered.append(b)
    return [b for b in ordered if b not in failed and _browser_profile_exists(b)]


def _mark_cookie_browser_working(browser: str):
    global _WORKING_COOKIE_BROWSER
    with _COOKIE_LOCK:
        _WORKING_COOKIE_BROWSER = browser
        _FAILED_COOKIE_BROWSERS.discard(browser)


def _mark_cookie_browser_failed(browser: str):
    global _WORKING_COOKIE_BROWSER
    with _COOKIE_LOCK:
        _FAILED_COOKIE_BROWSERS.add(browser)
        if _WORKING_COOKIE_BROWSER == browser:
            _WORKING_COOKIE_BROWSER = ""


def is_ytdlp_bot_error(err: object) -> bool:
    msg = str(err or "").lower()
    if not msg:
        return False
    return (
        ("confirm you" in msg and "bot" in msg)
        or "not a bot" in msg
        or "sign in to confirm" in msg
        or "login_required" in msg
    )


def _is_cookie_db_error(err: object) -> bool:
    msg = str(err or "").lower()
    if not msg:
        return False
    return any(
        tok in msg
        for tok in (
            "could not copy",
            "cookie database",
            "failed to decrypt",
            "app-bound",
            "dpapi",
            "keyring",
            "could not find",
            "database is locked",
            "permission denied",
            "chrome cookie",
            "edge cookie",
            "firefox cookie",
        )
    )


def _build_bot_error_message() -> str:
    return (
        "YouTube bloqueó temporalmente esta red con verificación anti-bot "
        "tras probar automáticamente IPv4, múltiples clientes, cookies del navegador y actualización de yt-dlp.\n"
        "Espera unos minutos, cambia de red/VPN o inicia sesión en YouTube en Firefox para desbloquearlo."
    )


def _get_cached_bot_error(target: str) -> str:
    key = str(target or "").strip().lower()
    if not key:
        return ""
    sig = _get_cookies_signature()
    now = time.monotonic()
    with _BOT_CACHE_LOCK:
        entry = _BOT_BLOCK_CACHE.get(key)
        if entry is None:
            return ""
        ts, saved_sig, msg = entry
        if saved_sig != sig or (now - ts) > _BOT_BLOCK_TTL_SECONDS:
            _BOT_BLOCK_CACHE.pop(key, None)
            return ""
        return msg


def _set_cached_bot_error(target: str, msg: str):
    key = str(target or "").strip().lower()
    if not key or not msg:
        return
    sig = _get_cookies_signature()
    now = time.monotonic()
    with _BOT_CACHE_LOCK:
        _BOT_BLOCK_CACHE[key] = (now, sig, msg)
        if len(_BOT_BLOCK_CACHE) > 40:
            oldest = min(_BOT_BLOCK_CACHE.items(), key=lambda kv: kv[1][0])[0]
            _BOT_BLOCK_CACHE.pop(oldest, None)


def _clear_cached_bot_error(target: str):
    key = str(target or "").strip().lower()
    if not key:
        return
    with _BOT_CACHE_LOCK:
        _BOT_BLOCK_CACHE.pop(key, None)


def _detect_js_runtimes() -> dict:
    deno_exe = FFMPEG_BIN_DIR / ("deno.exe" if os.name == "nt" else "deno")
    if deno_exe.is_file():
        return {"deno": {"path": str(deno_exe)}}
    sys_deno = shutil.which("deno")
    if sys_deno:
        return {"deno": {"path": str(sys_deno)}}
    sys_node = shutil.which("node")
    if sys_node:
        return {"node": {"path": str(sys_node)}}
    return {}


def apply_ytdlp_auth_opts(
    opts: dict,
    cookie_file: Path | None = None,
    cookie_browser: str | None = None,
    use_default_file: bool = True,
) -> dict:
    if not isinstance(opts, dict):
        return opts
    resolved_file = cookie_file if cookie_file is not None else (get_ytdlp_cookies_file() if use_default_file else None)
    if resolved_file is not None:
        opts["cookiefile"] = str(resolved_file)
        opts.pop("cookiesfrombrowser", None)
    elif cookie_browser:
        opts["cookiesfrombrowser"] = (cookie_browser,)
        opts.pop("cookiefile", None)
    else:
        with _COOKIE_LOCK:
            working_b = _WORKING_COOKIE_BROWSER
        if working_b and _read_cookie_config()[1] != "none":
            opts["cookiesfrombrowser"] = (working_b,)
    if "js_runtimes" not in opts:
        runtimes = _detect_js_runtimes()
        if runtimes:
            opts["js_runtimes"] = runtimes
    return opts


def _with_yt_client(
    base_opts: dict,
    player_clients: list[str] | None,
    force_ipv4: bool = False,
) -> dict:
    opts = dict(base_opts)
    ex_args = dict(opts.get("extractor_args") or {})
    yt_args = dict(ex_args.get("youtube") or {})
    if player_clients:
        yt_args["player_client"] = list(player_clients)
    else:
        yt_args.pop("player_client", None)
    if yt_args:
        ex_args["youtube"] = yt_args
        opts["extractor_args"] = ex_args
    if force_ipv4:
        opts["source_address"] = "0.0.0.0"
    else:
        opts.pop("source_address", None)
    return opts


def auto_update_ytdlp(progress_cb=None, force: bool = False) -> bool:
    global _YTDLP_AUTO_UPDATED, _YTDLP_LAST_UPDATE_TS, _YTDLP_READY
    if is_frozen() or _SHUTTING_DOWN:
        return False
    now = time.monotonic()
    with _YTDLP_UPDATE_LOCK:
        if not force and _YTDLP_AUTO_UPDATED and (now - _YTDLP_LAST_UPDATE_TS) < 21600.0:
            return False
        _YTDLP_AUTO_UPDATED = True
        _YTDLP_LAST_UPDATE_TS = now
        try:
            old_ver = ""
            if "yt_dlp" in sys.modules:
                old_ver = str(getattr(getattr(sys.modules["yt_dlp"], "version", None), "__version__", "") or "")
            if progress_cb:
                progress_cb(0, "Actualizando yt-dlp automáticamente para evitar bloqueo de YouTube...")
            print("[Niki] Auto-actualizando yt-dlp[default]...")
            kwargs = {"capture_output": True, "text": True, "timeout": 120}
            kwargs.update(win_silent_subprocess_kwargs())
            proc = subprocess.run(
                [sys.executable, "-m", "pip", "install", "--upgrade", "--progress-bar", "off", "yt-dlp[default]"],
                **kwargs,
            )
            if proc.returncode != 0:
                proc = subprocess.run(
                    [sys.executable, "-m", "pip", "install", "--upgrade", "--progress-bar", "off", "yt-dlp"],
                    **kwargs,
                )
            if proc.returncode != 0:
                return False
            importlib.invalidate_caches()
            ver_proc = subprocess.run(
                [sys.executable, "-c", "import yt_dlp; print(yt_dlp.version.__version__)"],
                **kwargs,
            )
            new_ver = (ver_proc.stdout or "").strip() if ver_proc.returncode == 0 else ""
            if new_ver and new_ver != old_ver:
                for mod_name in list(sys.modules.keys()):
                    if mod_name == "yt_dlp" or mod_name.startswith("yt_dlp."):
                        sys.modules.pop(mod_name, None)
                _YTDLP_READY = False
                ensure_ytdlp_installed()
                print(f"[Niki] yt-dlp actualizado: {old_ver or '?'} -> {new_ver}")
                return True
            return bool(new_ver)
        except Exception:
            return False


def extract_ytdlp_info_resilient(
    url: str,
    base_opts: dict,
    download: bool = False,
    is_cancelled_fn=None,
    progress_cb=None,
    allow_auto_update: bool = True,
) -> dict | None:
    import yt_dlp

    def _cancelled() -> bool:
        try:
            return bool(is_cancelled_fn and is_cancelled_fn())
        except Exception:
            return False

    base_prepared = dict(base_opts)
    base_prepared.setdefault("logger", _YtDlpSilentLogger())
    apply_ytdlp_auth_opts(base_prepared)

    is_yt = "youtu" in str(url or "").lower()
    if not is_yt:
        with yt_dlp.YoutubeDL(base_prepared) as ydl:
            res = ydl.extract_info(url, download=download)
        return res if isinstance(res, dict) else None

    has_cookies = _has_active_yt_cookies()
    prefer_ipv4 = _get_preferred_ipv4()
    attempts: list[tuple[list[str] | None, bool]] = [(None, prefer_ipv4)]
    if not prefer_ipv4:
        attempts.append((None, True))
    for batch in _get_yt_client_candidates(prefer_windows=False, has_cookies=has_cookies):
        if batch is None:
            continue
        pair = (batch, True)
        if pair not in attempts:
            attempts.append(pair)

    hit_bot_check = False
    last_exc: Exception | None = None

    def _try_once(opts_try: dict):
        with yt_dlp.YoutubeDL(opts_try) as ydl:
            return ydl.extract_info(url, download=download)

    for clients, force_v4 in attempts:
        if _cancelled() or _SHUTTING_DOWN:
            return None
        opts_try = _with_yt_client(base_prepared, clients, force_ipv4=force_v4)
        try:
            info = _try_once(opts_try)
            _clear_cached_bot_error(url)
            _promote_yt_clients(clients, force_ipv4=force_v4)
            return info if isinstance(info, dict) else None
        except Exception as exc:
            last_exc = exc
            if is_ytdlp_bot_error(exc):
                hit_bot_check = True
                continue
            err_l = str(exc).lower()
            if any(k in err_l for k in ("drm", "private video", "video unavailable", "copyright", "members-only")):
                raise
            continue

    if hit_bot_check and get_ytdlp_cookies_file() is None:
        for browser in _get_cookie_browser_fallbacks():
            if _cancelled() or _SHUTTING_DOWN:
                return None
            for clients in (None, ["tv_downgraded", "web"], ["web_embedded"]):
                if _cancelled() or _SHUTTING_DOWN:
                    return None
                opts_b = dict(base_prepared)
                apply_ytdlp_auth_opts(opts_b, cookie_browser=browser, use_default_file=False)
                opts_b = _with_yt_client(opts_b, clients, force_ipv4=True)
                try:
                    info = _try_once(opts_b)
                    _mark_cookie_browser_working(browser)
                    _clear_cached_bot_error(url)
                    _promote_yt_clients(clients, force_ipv4=True)
                    print(f"[Niki] Sesion YouTube verificada con cookies de {browser}")
                    return info if isinstance(info, dict) else None
                except Exception as retry_exc:
                    last_exc = retry_exc
                    if _is_cookie_db_error(retry_exc):
                        _mark_cookie_browser_failed(browser)
                        break
                    continue

    if hit_bot_check and allow_auto_update and not _cancelled() and not _SHUTTING_DOWN:
        if auto_update_ytdlp(progress_cb=progress_cb):
            import yt_dlp as _yt_new
            yt_dlp = _yt_new
            for clients, force_v4 in ((None, True), (["web_embedded"], True), (["web_safari"], True), (["mweb"], True)):
                if _cancelled() or _SHUTTING_DOWN:
                    return None
                opts_u = _with_yt_client(base_prepared, clients, force_ipv4=force_v4)
                try:
                    info = _try_once(opts_u)
                    _clear_cached_bot_error(url)
                    _promote_yt_clients(clients, force_ipv4=force_v4)
                    print("[Niki] YouTube resuelto tras auto-actualizar yt-dlp")
                    return info if isinstance(info, dict) else None
                except Exception as upd_exc:
                    last_exc = upd_exc
                    continue

    if hit_bot_check:
        msg = _build_bot_error_message()
        _set_cached_bot_error(url, msg)
        raise RuntimeError(msg)
    if last_exc is not None:
        raise last_exc
    return None


def _base_ytdlp_opts(timeout: int = 10, ffmpeg_dir: str | None = None) -> dict:
    ensure_storage_dirs()
    opts: dict = {
        "quiet": True,
        "no_warnings": True,
        "nocolor": True,
        "skip_download": True,
        "check_formats": False,
        "cachedir": str(YTDLP_CACHE_DIR),
        "socket_timeout": timeout,
        "retries": 2,
        "extractor_retries": 1,
        "extractor_args": {"youtube": {"skip": ["translated_subs"]}},
        "logger": _YtDlpSilentLogger(),
    }
    if not ffmpeg_dir:
        local_ff = FFMPEG_BIN_DIR / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg")
        if local_ff.is_file():
            ffmpeg_dir = str(FFMPEG_BIN_DIR)
    if ffmpeg_dir:
        opts["ffmpeg_location"] = ffmpeg_dir
    apply_ytdlp_auth_opts(opts)
    return opts


def format_duration(seconds) -> str:
    try:
        sec = int(float(seconds or 0))
    except (TypeError, ValueError):
        return ""
    if sec <= 0:
        return ""
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h > 0 else f"{m}:{s:02d}"


def format_views(count) -> str:
    try:
        n = int(count or 0)
    except (TypeError, ValueError):
        return ""
    if n <= 0:
        return ""
    if n >= 1_000_000_000:
        return f"{n / 1_000_000_000:.1f}B vistas"
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M vistas"
    if n >= 1_000:
        return f"{n / 1_000:.1f}K vistas"
    return f"{n} vistas"


def format_subscribers(count) -> str:
    try:
        n = int(count or 0)
    except (TypeError, ValueError):
        return ""
    if n <= 0:
        return ""
    if n >= 1_000_000_000:
        return f"{n / 1_000_000_000:.1f}B suscriptores"
    if n >= 1_000_000:
        return f"{n / 1_000_000:.2f}".rstrip("0").rstrip(".") + "M suscriptores"
    if n >= 1_000:
        return f"{n / 1_000:.1f}".rstrip("0").rstrip(".") + "K suscriptores"
    return f"{n} suscriptores"


def ensure_ytdlp_installed(progress_cb=None) -> bool:
    global _YTDLP_READY
    if _YTDLP_READY:
        return True
    try:
        import yt_dlp  # noqa: F401
        _YTDLP_READY = True
        return True
    except ImportError:
        if is_frozen():
            return False
        if progress_cb:
            progress_cb(0, "Instalando motor de consulta/descarga (yt-dlp)...")
        cmd = [sys.executable, "-m", "pip", "install", "--upgrade", "--progress-bar", "off", "yt-dlp"]
        kwargs = {"capture_output": True, "text": True}
        kwargs.update(win_silent_subprocess_kwargs())
        proc = subprocess.run(cmd, **kwargs)
        if proc.returncode == 0:
            importlib.invalidate_caches()
            try:
                import yt_dlp  # noqa: F401
                _YTDLP_READY = True
                return True
            except ImportError:
                return False
        return False


def _http_get_json(url: str, timeout: int = 8):
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": HTTP_UA,
            "Accept": "application/json, text/plain, */*",
            "Accept-Encoding": "gzip",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout, context=get_ssl_context()) as resp:
        raw_bytes = resp.read(10_000_000)
        encoding = str(resp.headers.get("Content-Encoding") or "").lower()
    if "gzip" in encoding:
        raw_bytes = gzip.decompress(raw_bytes)
    return json.loads(raw_bytes.decode("utf-8", errors="replace"))


def _prune_old_files(folder: Path, max_files: int, force: bool = False):
    folder_key = str(folder)
    with _PRUNE_LOCK:
        if not force:
            count = _PRUNE_COUNTERS.get(folder_key, 0) + 1
            if count < PRUNE_EVERY_N_WRITES:
                _PRUNE_COUNTERS[folder_key] = count
                return
        _PRUNE_COUNTERS[folder_key] = 0
    try:
        files = [p for p in folder.iterdir() if p.is_file() and not p.name.endswith(".tmp")]
        if len(files) <= max_files:
            return
        files.sort(key=lambda p: p.stat().st_mtime)
        for p in files[: len(files) - max_files]:
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass
    except OSError:
        pass


def _search_cache_path(source_id: str, query: str, limit: int, offset: int = 0) -> Path:
    key = f"v2|{source_id}|{limit}|{max(0, int(offset))}|{query.strip().lower()}"
    digest = hashlib.sha1(key.encode("utf-8")).hexdigest()
    return SEARCH_CACHE_DIR / f"{digest}.json"


def load_cached_search(source_id: str, query: str, limit: int, offset: int = 0) -> dict | None:
    ensure_storage_dirs()
    path = _search_cache_path(source_id, query, limit, offset=offset)
    if not path.is_file():
        return None
    try:
        age = datetime.datetime.now().timestamp() - path.stat().st_mtime
        if age > SEARCH_CACHE_TTL_SECONDS:
            return None
        with _CACHE_LOCK:
            data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("items"), list):
            data["from_cache"] = True
            return data
    except Exception:
        return None
    return None


def save_cached_search(source_id: str, query: str, limit: int, payload: dict, offset: int = 0):
    ensure_storage_dirs()
    path = _search_cache_path(source_id, query, limit, offset=offset)
    try:
        to_save = dict(payload)
        to_save["from_cache"] = False
        serialized = json.dumps(to_save, ensure_ascii=False)
        with _CACHE_LOCK:
            _atomic_write_text(path, serialized)
        _prune_old_files(SEARCH_CACHE_DIR, MAX_SEARCH_CACHE_FILES)
    except Exception:
        pass


def clear_all_caches() -> tuple[int, int]:
    global _DIRS_READY
    _DIRS_READY = False
    ensure_storage_dirs()
    removed_thumbs = 0
    removed_json = 0
    with _STREAM_CACHE_LOCK:
        _STREAM_CACHE.clear()
    with _STREAM_PAIR_CACHE_LOCK:
        _STREAM_PAIR_CACHE.clear()
        _FORMATS_INFO_CACHE.clear()
        _QUALITIES_CACHE.clear()
    with _CHANNEL_CACHE_LOCK:
        _CHANNEL_CACHE.clear()
    with _CACHE_LOCK:
        for p in CHANNEL_CACHE_DIR.glob("*.json"):
            if p.is_file():
                try:
                    p.unlink(missing_ok=True)
                    removed_json += 1
                except OSError:
                    pass
        for p in THUMBS_DIR.glob("*"):
            if p.is_file():
                try:
                    p.unlink(missing_ok=True)
                    removed_thumbs += 1
                except OSError:
                    pass
        for p in SEARCH_CACHE_DIR.glob("*.json"):
            if p.is_file():
                try:
                    p.unlink(missing_ok=True)
                    removed_json += 1
                except OSError:
                    pass
    return removed_thumbs, removed_json


def _upgrade_ytm_cover_url(url: str, size: int = 544) -> str:
    clean = str(url or "").strip()
    if not clean:
        return ""
    low = clean.lower()
    if "googleusercontent.com" not in low and "ggpht.com" not in low:
        return clean
    if re.search(r"=w\d+-h\d+", clean):
        return re.sub(r"=w\d+-h\d+[^\"'&\s]*", f"=w{size}-h{size}-l90-rj", clean)
    if re.search(r"=s\d+", clean):
        return re.sub(r"=s\d+[^\"'&\s]*", f"=s{size}", clean)
    return clean


def _pick_best_thumbnail(entry: dict, fallback_url: str = "", prefer_square: bool = False) -> str:
    thumbs = entry.get("thumbnails")
    if isinstance(thumbs, list) and thumbs:
        scored = []
        for t in thumbs:
            if not isinstance(t, dict):
                continue
            u = str(t.get("url") or "").strip()
            if not u.startswith(("http://", "https://")):
                continue
            ul = u.lower()
            if "/default.jpg" in ul:
                continue
            try:
                w = int(t.get("width") or 0)
                h = int(t.get("height") or 0)
            except (TypeError, ValueError):
                w, h = 0, 0

            if prefer_square:
                is_guc = 0 if ("googleusercontent.com" in ul or "ggpht.com" in ul) else 1
                is_sq = 1
                if w > 0 and h > 0:
                    ratio = w / float(h)
                    is_sq = 0 if (0.88 <= ratio <= 1.15) else 1
                elif is_guc == 0:
                    is_sq = 0
                up_u = _upgrade_ytm_cover_url(u, 544) if is_guc == 0 else u
                scored.append((is_guc, is_sq, 0 if w >= 400 else 1, -w, -h, up_u))
                continue

            is_16_9 = 0
            if w > 0 and h > 0:
                ratio = w / float(h)
                is_16_9 = 0 if (1.60 <= ratio <= 1.92) else 1
            elif "hq720" in ul or "maxresdefault" in ul or "mqdefault" in ul:
                is_16_9 = 0
            else:
                is_16_9 = 2

            is_hq43 = 1 if ("/hqdefault.jpg" in ul and "sqp=" not in ul) else 0
            is_hd_name = 0 if ("hq720" in ul or "maxresdefault" in ul) else 1
            target_w = 1280 if ("hq720" in ul or "maxresdefault" in ul) else 720
            size_penalty = abs((w or 320) - target_w)
            prefer_ext = 0 if (".jpg" in ul or ".jpeg" in ul or ".png" in ul) else 1
            scored.append((is_hq43, is_16_9, is_hd_name, 0 if w >= 480 else 1, size_penalty, prefer_ext, -w, -h, u))
        if scored:
            scored.sort()
            return scored[0][-1]
    thumb = str(entry.get("thumbnail") or "").strip()
    if thumb.startswith(("http://", "https://")):
        return _upgrade_ytm_cover_url(thumb, 544) if prefer_square else thumb
    return fallback_url


def _make_item(
    item_id: str,
    title: str,
    artist: str,
    url: str,
    thumbnail: str,
    platform: str,
    platform_name: str,
    platform_color: str,
    kind: str,
    duration=0,
    views=0,
    album: str = "",
    stream_direct: str = "",
    download_query: str = "",
    downloadable: bool = True,
) -> dict:
    try:
        dur_val = int(float(duration or 0))
    except (TypeError, ValueError):
        dur_val = 0
    try:
        views_val = int(views or 0)
    except (TypeError, ValueError):
        views_val = 0
    return {
        "id": str(item_id or hashlib.sha1((url or title).encode("utf-8")).hexdigest()[:12]),
        "title": str(title or "Sin título").strip(),
        "artist": str(artist or "").strip(),
        "album": str(album or "").strip(),
        "duration": dur_val,
        "duration_text": format_duration(dur_val),
        "views": views_val,
        "views_text": format_views(views_val),
        "url": str(url or "").strip(),
        "thumbnail": str(thumbnail or "").strip(),
        "platform": str(platform or "custom"),
        "platform_name": str(platform_name or platform or "Fuente"),
        "platform_color": str(platform_color or "#0B57D0"),
        "kind": "music" if kind == "music" else "video",
        "stream_direct": str(stream_direct or "").strip(),
        "download_query": str(download_query or "").strip(),
        "downloadable": bool(downloadable),
    }


_ACCENT_TABLE = str.maketrans("áéíóúüñàèìòùÁÉÍÓÚÜÑÀÈÌÒÙ", "aeiouunaeiouAEIOUUNAEIOU")


def _norm_text(text: str) -> str:
    cleaned = str(text or "").translate(_ACCENT_TABLE).lower()
    return " ".join("".join(ch if (ch.isalnum() or ch == " ") else " " for ch in cleaned).split())


def _is_youtube_channel_url(url: str) -> bool:
    clean = str(url or "").strip()
    if not clean.startswith(("http://", "https://")):
        return False
    parsed = urllib.parse.urlparse(clean)
    host = parsed.netloc.lower()
    if "youtube.com" not in host:
        return False
    path = parsed.path.lower().rstrip("/")
    return (
        path.startswith("/@")
        or path.startswith("/channel/")
        or path.startswith("/c/")
        or path.startswith("/user/")
    )


def _is_youtube_playlist_url(url: str) -> bool:
    clean = str(url or "").strip()
    if not clean.startswith(("http://", "https://")):
        return False
    parsed = urllib.parse.urlparse(clean)
    host = parsed.netloc.lower()
    if "youtube.com" not in host:
        return False
    path = parsed.path.lower().rstrip("/")
    qs = urllib.parse.parse_qs(parsed.query)
    if path == "/playlist" and "list" in qs:
        return True
    return False


def _normalize_channel_base_url(url: str) -> str:
    clean = str(url or "").strip()
    if not clean:
        return ""
    parsed = urllib.parse.urlparse(clean)
    host = parsed.netloc.lower()
    if host in ("www.youtube.com", "youtube.com", "m.youtube.com", "music.youtube.com"):
        path = parsed.path.rstrip("/")
        lower_path = path.lower()
        for tab in ("/videos", "/shorts", "/streams", "/playlists", "/live", "/releases", "/featured", "/about", "/community"):
            if lower_path.endswith(tab):
                path = path[: -len(tab)]
                break
        if path:
            return urllib.parse.urlunparse(("https", "www.youtube.com", path, "", "", ""))
    return clean.rstrip("/")


def _normalize_channel_videos_url(url: str) -> str:
    clean = str(url or "").strip()
    if not clean:
        return ""
    parsed = urllib.parse.urlparse(clean)
    host = parsed.netloc.lower()
    if host not in ("www.youtube.com", "youtube.com", "m.youtube.com"):
        return clean
    path = parsed.path.rstrip("/")
    lower_path = path.lower()
    valid_tabs = ("/videos", "/shorts", "/streams", "/playlists", "/live", "/releases")
    if lower_path.endswith(valid_tabs):
        return clean
    if (
        lower_path.startswith("/@")
        or lower_path.startswith("/channel/")
        or lower_path.startswith("/c/")
        or lower_path.startswith("/user/")
    ):
        rebuilt = parsed._replace(path=f"{path}/videos", query="", fragment="")
        return urllib.parse.urlunparse(rebuilt)
    return clean


def _channel_cache_key(channel_url: str) -> str:
    base = _normalize_channel_base_url(channel_url).lower()
    return base


def _channel_cache_path(channel_key: str) -> Path:
    digest = hashlib.sha1(channel_key.encode("utf-8")).hexdigest()
    return CHANNEL_CACHE_DIR / f"{digest}.json"


def _peek_cached_channel_profile(channel_url: str) -> dict | None:
    key = _channel_cache_key(channel_url)
    if not key:
        return None
    now = datetime.datetime.now().timestamp()
    with _CHANNEL_CACHE_LOCK:
        entry = _CHANNEL_CACHE.get(key)
        if entry is not None:
            ts, data = entry
            if (now - ts) <= CHANNEL_CACHE_TTL_SECONDS:
                _CHANNEL_CACHE.move_to_end(key)
                return dict(data)
            _CHANNEL_CACHE.pop(key, None)
    ensure_storage_dirs()
    path = _channel_cache_path(key)
    if path.is_file():
        try:
            if (now - path.stat().st_mtime) <= CHANNEL_CACHE_TTL_SECONDS:
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict) and data.get("url"):
                    with _CHANNEL_CACHE_LOCK:
                        _CHANNEL_CACHE[key] = (now, data)
                        _CHANNEL_CACHE.move_to_end(key)
                        while len(_CHANNEL_CACHE) > MAX_CHANNEL_CACHE_ITEMS:
                            _CHANNEL_CACHE.popitem(last=False)
                    return dict(data)
        except Exception:
            pass
    return None


def _store_channel_profile(profile: dict, extra_keys: list[str] | None = None):
    if not isinstance(profile, dict):
        return
    base_url = _normalize_channel_base_url(str(profile.get("url") or ""))
    if not base_url:
        return
    clean = dict(profile)
    clean["url"] = base_url
    keys = {_channel_cache_key(base_url)}
    ch_id = str(clean.get("id") or "").strip()
    if ch_id.startswith("UC"):
        keys.add(_channel_cache_key(f"https://www.youtube.com/channel/{ch_id}"))
    handle = str(clean.get("handle") or "").strip()
    if handle.startswith("@"):
        keys.add(_channel_cache_key(f"https://www.youtube.com/{handle}"))
    for k in (extra_keys or []):
        nk = _channel_cache_key(k)
        if nk:
            keys.add(nk)

    now = datetime.datetime.now().timestamp()
    serialized = json.dumps(clean, ensure_ascii=False)
    with _CHANNEL_CACHE_LOCK:
        for k in keys:
            if not k:
                continue
            _CHANNEL_CACHE[k] = (now, clean)
            _CHANNEL_CACHE.move_to_end(k)
        while len(_CHANNEL_CACHE) > MAX_CHANNEL_CACHE_ITEMS:
            _CHANNEL_CACHE.popitem(last=False)
    ensure_storage_dirs()
    try:
        for k in keys:
            if k:
                _atomic_write_text(_channel_cache_path(k), serialized)
        _prune_old_files(CHANNEL_CACHE_DIR, MAX_CHANNEL_CACHE_FILES)
    except Exception:
        pass


def _pick_channel_avatar_and_banner(info: dict) -> tuple[str, str]:
    avatar = ""
    banner = ""
    thumbs = info.get("thumbnails")
    if isinstance(thumbs, list):
        av_cands: list[tuple[int, int, str]] = []
        bn_cands: list[tuple[int, int, str]] = []
        for t in thumbs:
            if not isinstance(t, dict):
                continue
            u = str(t.get("url") or "").strip()
            if not u.startswith(("http://", "https://")):
                continue
            tid = str(t.get("id") or "").lower()
            try:
                w = int(t.get("width") or 0)
                h = int(t.get("height") or 0)
            except (TypeError, ValueError):
                w, h = 0, 0
            ratio = (w / float(h)) if (w > 0 and h > 0) else 0.0
            if "avatar" in tid or (0.85 <= ratio <= 1.18 and w >= 48):
                av_cands.append((1 if "avatar_uncropped" in tid else 0, w, u))
            elif "banner" in tid or (ratio >= 2.2 and w >= 400):
                bn_cands.append((1 if "banner" in tid else 0, w, u))
        if av_cands:
            av_cands.sort(reverse=True)
            avatar = av_cands[0][2]
        if bn_cands:
            bn_cands.sort(reverse=True)
            banner = bn_cands[0][2]
    return avatar, banner


def _extract_channel_meta_from_info(info: dict, ch_url: str, ch_name: str, ch_id: str) -> dict:
    avatar, banner = _pick_channel_avatar_and_banner(info)
    try:
        subs = int(info.get("channel_follower_count") or 0)
    except (TypeError, ValueError):
        subs = 0
    handle = str(info.get("uploader_id") or "").strip()
    if handle and not handle.startswith("@") and not handle.startswith("UC"):
        handle = f"@{handle}"
    elif handle.startswith("UC"):
        handle = ""
    desc = str(info.get("description") or "").strip()
    return {
        "id": ch_id,
        "name": ch_name,
        "handle": handle,
        "url": _normalize_channel_base_url(ch_url),
        "avatar": avatar,
        "banner": banner,
        "subscribers": subs,
        "subscribers_text": format_subscribers(subs),
        "description": desc[:400],
    }


def _scrape_yt_channel_profile(channel_url: str) -> dict | None:
    base_url = _normalize_channel_base_url(channel_url)
    if not base_url or "youtube.com" not in base_url.lower():
        return None
    req = urllib.request.Request(
        base_url,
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
            raw_bytes = resp.read(3_500_000)
            enc = str(resp.headers.get("Content-Encoding") or "").lower()
    except Exception:
        return None
    if "gzip" in enc:
        try:
            raw_bytes = gzip.decompress(raw_bytes)
        except Exception:
            pass
    page = raw_bytes.decode("utf-8", errors="replace")
    if not page:
        return None

    m_name = re.search(r'<meta[^>]+property="og:title"[^>]+content="([^"]+)"', page)
    m_av = re.search(r'<meta[^>]+property="og:image"[^>]+content="([^"]+)"', page)
    m_desc = re.search(r'<meta[^>]+property="og:description"[^>]+content="([^"]*)"', page)
    m_canon = re.search(r'<link[^>]+rel="canonical"[^>]+href="(https://www\.youtube\.com/channel/UC[^"]+)"', page)

    name = html.unescape(m_name.group(1)).strip() if m_name else ""
    avatar = html.unescape(m_av.group(1)).strip() if m_av else ""
    desc = html.unescape(m_desc.group(1)).strip() if m_desc else ""
    canon_url = m_canon.group(1).strip() if m_canon else base_url
    ch_id = canon_url.rsplit("/channel/", 1)[-1].split("/")[0].strip() if "/channel/" in canon_url else ""

    handle = ""
    if "/@" in base_url:
        handle = "@" + base_url.split("/@", 1)[1].split("/")[0].strip()
    else:
        m_handle = re.search(r'"canonicalBaseUrl"\s*:\s*"(/@[^"]+)"', page)
        if m_handle:
            handle = m_handle.group(1).lstrip("/").strip()

    subs_text = ""
    for pat in (
        r'"subscriberCountText"\s*:\s*\{"simpleText"\s*:\s*"([^"]+)"',
        r'"subscriberCountText"\s*:\s*\{"accessibility"\s*:\s*\{"accessibilityData"\s*:\s*\{"label"\s*:\s*"([^"]+)"',
        r'"metadataParts"\s*:\s*\[\{"text"\s*:\s*\{"content"\s*:\s*"([^"]*(?:suscriptor|subscriber)[^"]*)"',
        r'"content"\s*:\s*"([0-9][0-9.,\sKMBkmb]*\s*(?:de\s+)?(?:suscriptores|suscriptor|subscribers|subscriber))"',
    ):
        ms = re.search(pat, page, flags=re.IGNORECASE)
        if ms:
            subs_text = ms.group(1).strip()
            break

    banner = ""
    m_banner = re.search(
        r'"(?:tvBanner|banner)"\s*:\s*\{"thumbnails"\s*:\s*\[([^\]]+)\]',
        page,
    )
    if m_banner:
        urls = re.findall(r'"url"\s*:\s*"(https://[^"]+)"', m_banner.group(1))
        if urls:
            banner = urls[-1].replace("\\u0026", "&")

    if not name and not avatar:
        return None
    return {
        "id": ch_id,
        "name": name,
        "handle": handle,
        "url": _normalize_channel_base_url(canon_url if canon_url else base_url),
        "avatar": avatar,
        "banner": banner,
        "subscribers": 0,
        "subscribers_text": subs_text,
        "description": desc[:400],
    }


def get_channel_profile(channel_url: str, force_refresh: bool = False) -> dict | None:
    clean = _normalize_channel_base_url(channel_url)
    if not clean:
        return None
    key = _channel_cache_key(clean)
    if not force_refresh:
        cached = _peek_cached_channel_profile(clean)
        if cached is not None and cached.get("avatar"):
            return cached

    with _CHANNEL_CACHE_LOCK:
        inflight = _CHANNEL_INFLIGHT_EVENTS.get(key)
        if inflight is None:
            ev = threading.Event()
            _CHANNEL_INFLIGHT_EVENTS[key] = ev
            owner = True
        else:
            ev = inflight
            owner = False

    if not owner:
        ev.wait(timeout=8.0)
        return _peek_cached_channel_profile(clean)

    try:
        scraped = _scrape_yt_channel_profile(clean)
        if scraped:
            prev = _peek_cached_channel_profile(clean) or {}
            merged = {
                "id": scraped.get("id") or prev.get("id") or "",
                "name": scraped.get("name") or prev.get("name") or "",
                "handle": scraped.get("handle") or prev.get("handle") or "",
                "url": clean,
                "avatar": scraped.get("avatar") or prev.get("avatar") or "",
                "banner": scraped.get("banner") or prev.get("banner") or "",
                "subscribers": int(prev.get("subscribers") or scraped.get("subscribers") or 0),
                "subscribers_text": scraped.get("subscribers_text") or prev.get("subscribers_text") or "",
                "description": scraped.get("description") or prev.get("description") or "",
            }
            _store_channel_profile(merged, extra_keys=[channel_url, scraped.get("url") or ""])
            return merged
        return _peek_cached_channel_profile(clean)
    finally:
        with _CHANNEL_CACHE_LOCK:
            done_ev = _CHANNEL_INFLIGHT_EVENTS.pop(key, None)
            if done_ev is not None:
                done_ev.set()


def get_channel_url_from_video(video_url: str, timeout: int = 6) -> str:
    """Obtiene y cachea la URL real del canal de YouTube a partir de una URL de video."""
    clean = str(video_url or "").strip()
    if not clean.startswith(("http://", "https://")) or "youtu" not in clean.lower():
        return ""
    vid_id = _extract_yt_video_id({"url": clean})
    cache_key = f"vch:{vid_id.lower()}" if vid_id else f"vch:{hashlib.sha1(clean.encode('utf-8')).hexdigest()[:16]}"
    now = datetime.datetime.now().timestamp()
    with _CHANNEL_CACHE_LOCK:
        entry = _CHANNEL_CACHE.get(cache_key)
        if entry is not None:
            ts, data = entry
            if (now - ts) <= CHANNEL_CACHE_TTL_SECONDS:
                _CHANNEL_CACHE.move_to_end(cache_key)
                return str((data or {}).get("channel_url") or "")
            _CHANNEL_CACHE.pop(cache_key, None)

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
        with urllib.request.urlopen(req, timeout=timeout, context=get_ssl_context()) as resp:
            raw = resp.read(2_500_000)
            enc = str(resp.headers.get("Content-Encoding") or "").lower()
    except Exception:
        return ""
    if "gzip" in enc:
        try:
            raw = gzip.decompress(raw)
        except Exception:
            pass
    page = raw.decode("utf-8", errors="replace")
    found_url = ""
    m_prof = re.search(r'"ownerProfileUrl"\s*:\s*"(http[^"]+)"', page)
    if m_prof:
        try:
            found_url = json.loads('"' + m_prof.group(1) + '"').strip()
        except Exception:
            found_url = ""
    if not found_url:
        m_cid = re.search(r'"(?:externalChannelId|channelId)"\s*:\s*"(UC[\w-]{20,})"', page)
        if m_cid:
            found_url = f"https://www.youtube.com/channel/{m_cid.group(1)}"
    found_url = _normalize_channel_base_url(found_url) if found_url else ""
    if found_url:
        with _CHANNEL_CACHE_LOCK:
            _CHANNEL_CACHE[cache_key] = (now, {"channel_url": found_url})
            _CHANNEL_CACHE.move_to_end(cache_key)
            while len(_CHANNEL_CACHE) > MAX_CHANNEL_CACHE_ITEMS:
                _CHANNEL_CACHE.popitem(last=False)
    return found_url


def get_channel_avatars_batch(channel_urls: list[str], max_workers: int = 4) -> dict[str, dict]:
    """Obtiene en paralelo perfiles/avatares de canales únicos (cache-first)."""
    result: dict[str, dict] = {}
    missing: list[str] = []
    seen_norm: set[str] = set()
    for raw_url in channel_urls:
        clean = str(raw_url or "").strip()
        if not clean or "youtube.com" not in clean.lower():
            continue
        norm = _normalize_channel_base_url(clean)
        if norm in seen_norm:
            continue
        seen_norm.add(norm)
        cached = _peek_cached_channel_profile(norm)
        if cached and cached.get("avatar"):
            result[norm] = cached
            result[clean] = cached
        else:
            missing.append(norm)

    if missing and not _SHUTTING_DOWN:
        capped = missing[:18]
        pool = ThreadPoolExecutor(max_workers=max(1, min(max_workers, len(capped))))
        try:
            futs = {pool.submit(get_channel_profile, u): u for u in capped}
            for fut, norm_url in futs.items():
                if _SHUTTING_DOWN:
                    break
                try:
                    prof = fut.result(timeout=10)
                    if isinstance(prof, dict) and prof.get("avatar"):
                        result[norm_url] = prof
                except Exception:
                    continue
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
        for raw_url in channel_urls:
            clean = str(raw_url or "").strip()
            norm = _normalize_channel_base_url(clean)
            if norm in result and clean not in result:
                result[clean] = result[norm]
    return result


def _attach_cached_channel_avatars(items: list[dict]):
    for it in items:
        if not isinstance(it, dict):
            continue
        ch_url = str(it.get("channel_url") or "").strip()
        if not ch_url or it.get("channel_avatar"):
            continue
        prof = _peek_cached_channel_profile(ch_url)
        if prof:
            if prof.get("avatar"):
                it["channel_avatar"] = prof["avatar"]
            if prof.get("subscribers_text") and not it.get("channel_subscribers_text"):
                it["channel_subscribers_text"] = prof["subscribers_text"]


def _extract_yt_video_id(entry: dict) -> str:
    vid_id = str(entry.get("id") or "").strip()
    raw_url = str(entry.get("url") or entry.get("webpage_url") or "").strip()
    if raw_url.startswith(("http://", "https://")):
        parsed = urllib.parse.urlparse(raw_url)
        path = parsed.path
        if "watch" in path:
            qs = urllib.parse.parse_qs(parsed.query)
            v = (qs.get("v") or [""])[0].strip()
            if v:
                return v
        elif "/shorts/" in path:
            parts = path.split("/shorts/", 1)
            if len(parts) > 1 and parts[1].strip("/"):
                return parts[1].strip("/").split("/")[0]
        elif parsed.netloc.lower().endswith("youtu.be"):
            short_id = path.strip("/").split("/")[0]
            if short_id:
                return short_id
    return vid_id


def _yt_entry_to_item(
    e: dict,
    is_music: bool,
    fallback_artist: str = "",
    fallback_channel_url: str = "",
    fallback_channel_id: str = "",
) -> dict | None:
    if not isinstance(e, dict):
        return None
    entry_type = str(e.get("_type") or "").lower()
    ie_key = str(e.get("ie_key") or "").lower()
    raw_url = str(e.get("url") or e.get("webpage_url") or "").strip()
    title = str(e.get("title") or "").strip()
    if not title or title in ("[Private video]", "[Deleted video]"):
        return None
    if ie_key in ("youtubetab", "youtubeplaylist") or entry_type == "playlist":
        return None
    if raw_url and (_is_youtube_channel_url(raw_url) or _is_youtube_playlist_url(raw_url)):
        return None

    vid_id = _extract_yt_video_id(e)
    if not vid_id:
        return None
    if len(vid_id) >= 18 and vid_id.startswith(("UC", "PL", "OL", "RD")):
        return None

    if is_music:
        url = f"https://music.youtube.com/watch?v={vid_id}"
        platform, pname, color, kind = "yt_music", "YT Music", "#FF0033", "music"
    else:
        url = f"https://www.youtube.com/watch?v={vid_id}"
        platform, pname, color, kind = "youtube", "YouTube", "#FF0000", "video"

    fallback_thumb = f"https://i.ytimg.com/vi/{vid_id}/mqdefault.jpg"
    thumb = _pick_best_thumbnail(e, fallback_thumb, prefer_square=is_music)
    artist = str(e.get("channel") or e.get("uploader") or fallback_artist or "").strip()
    channel_url = str(e.get("channel_url") or e.get("uploader_url") or fallback_channel_url or "").strip()
    channel_id = str(e.get("channel_id") or e.get("uploader_id") or fallback_channel_id or "").strip()
    if not channel_url and channel_id.startswith("UC"):
        channel_url = f"https://www.youtube.com/channel/{channel_id}"

    item = _make_item(
        item_id=vid_id,
        title=title,
        artist=artist,
        url=url,
        thumbnail=thumb,
        platform=platform,
        platform_name=pname,
        platform_color=color,
        kind=kind,
        duration=e.get("duration"),
        views=e.get("view_count"),
    )
    if channel_id:
        item["channel_id"] = channel_id
    if channel_url:
        item["channel_url"] = _normalize_channel_base_url(channel_url)
        cached_ch = _peek_cached_channel_profile(item["channel_url"])
        if cached_ch:
            if cached_ch.get("avatar"):
                item["channel_avatar"] = cached_ch["avatar"]
            if cached_ch.get("subscribers_text"):
                item["channel_subscribers_text"] = cached_ch["subscribers_text"]
    return item


def _fetch_yt_tab_entries(
    tab_url: str,
    limit: int,
    offset: int,
    is_music: bool,
) -> tuple[list[dict], bool, dict | None]:
    if not ensure_ytdlp_installed():
        return [], False, None
    import yt_dlp

    safe_limit = 40 if int(limit or 0) <= 0 else max(1, int(limit))
    safe_offset = max(0, int(offset))
    start = safe_offset + 1
    end = safe_offset + safe_limit + 1
    target_url = _normalize_channel_videos_url(tab_url) if _is_youtube_channel_url(tab_url) else tab_url.strip()

    ydl_opts = _base_ytdlp_opts(timeout=12)
    ydl_opts["extract_flat"] = "in_playlist"
    ydl_opts["playliststart"] = start
    ydl_opts["playlistend"] = end
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(target_url, download=False)
    except Exception as exc:
        err_low = str(exc).lower()
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(target_url).query)
        pl_id = (qs.get("list") or [""])[0].strip()
        if pl_id.startswith("RD") and len(pl_id) == 13 and safe_offset == 0:
            seed_vid = pl_id[2:]
            try:
                mix_html = _yt_http_get_html(
                    f"https://www.youtube.com/watch?v={urllib.parse.quote(seed_vid)}&list={urllib.parse.quote(pl_id)}&hl=es-419",
                    timeout=10,
                )
                mix_data, _ = _yt_extract_initial_data(mix_html)
                panel_contents = (
                    (mix_data or {})
                    .get("contents", {})
                    .get("twoColumnWatchNextResults", {})
                    .get("playlist", {})
                    .get("playlist", {})
                    .get("contents")
                )
                if isinstance(panel_contents, list) and panel_contents:
                    mix_items: list[dict] = []
                    for entry in panel_contents[:safe_limit]:
                        pvr = entry.get("playlistPanelVideoRenderer") if isinstance(entry, dict) else None
                        if not isinstance(pvr, dict):
                            continue
                        vid_id = str(pvr.get("videoId") or "").strip()
                        v_title = _yt_read_text(pvr.get("title"))
                        if not vid_id or not v_title:
                            continue
                        artist, ch_url, ch_id = _yt_extract_nav_channel(pvr.get("longBylineText") or pvr.get("shortBylineText"))
                        dur_s = _yt_parse_duration_text(_yt_read_text(pvr.get("lengthText")))
                        thumb = _pick_best_thumbnail(pvr, f"https://i.ytimg.com/vi/{vid_id}/hqdefault.jpg")
                        v_url = f"https://music.youtube.com/watch?v={vid_id}" if is_music else f"https://www.youtube.com/watch?v={vid_id}"
                        m_item = _make_item(
                            item_id=vid_id,
                            title=v_title,
                            artist=artist,
                            url=v_url,
                            thumbnail=thumb,
                            platform="yt_music" if is_music else "youtube",
                            platform_name="YT Music" if is_music else "YouTube",
                            platform_color="#FF0033" if is_music else "#FF0000",
                            kind="music" if is_music else "video",
                            duration=dur_s,
                        )
                        if ch_id:
                            m_item["channel_id"] = ch_id
                        if ch_url:
                            m_item["channel_url"] = ch_url
                        mix_items.append(m_item)
                    if mix_items:
                        return mix_items, False, None
            except Exception:
                pass
        if "unviewable" in err_low or "private" in err_low:
            raise RuntimeError("Esta lista de YouTube es privada o es un Mix automático no accesible.")
        raise
    if not isinstance(info, dict):
        return [], False, None

    raw_entries = list(info.get("entries") or [])
    ch_name = str(info.get("channel") or info.get("uploader") or info.get("title") or "").strip()
    ch_url = str(info.get("channel_url") or info.get("uploader_url") or info.get("webpage_url") or target_url).strip()
    ch_id = str(info.get("channel_id") or info.get("uploader_id") or "").strip()
    has_more = len(raw_entries) > safe_limit

    ch_meta: dict | None = None
    if ch_url and _is_youtube_channel_url(ch_url):
        ch_meta = _extract_channel_meta_from_info(info, ch_url, ch_name, ch_id)
        if not ch_meta.get("avatar") or not ch_meta.get("subscribers_text"):
            enriched = get_channel_profile(ch_url)
            if enriched:
                for k in ("id", "name", "handle", "avatar", "banner", "subscribers_text", "description"):
                    if not ch_meta.get(k) and enriched.get(k):
                        ch_meta[k] = enriched[k]
                if not ch_meta.get("subscribers") and enriched.get("subscribers"):
                    ch_meta["subscribers"] = enriched["subscribers"]
        _store_channel_profile(ch_meta, extra_keys=[tab_url, ch_url])

    items: list[dict] = []
    for e in raw_entries[:safe_limit]:
        item = _yt_entry_to_item(
            e,
            is_music=is_music,
            fallback_artist=ch_name,
            fallback_channel_url=(ch_meta or {}).get("url") or ch_url,
            fallback_channel_id=ch_id,
        )
        if item:
            if ch_meta:
                if ch_meta.get("avatar") and not item.get("channel_avatar"):
                    item["channel_avatar"] = ch_meta["avatar"]
                if ch_meta.get("subscribers_text") and not item.get("channel_subscribers_text"):
                    item["channel_subscribers_text"] = ch_meta["subscribers_text"]
            items.append(item)

    return items, has_more, ch_meta


def _find_matching_channel(query: str, items: list[dict], tab_candidates: list[dict]) -> dict | None:
    q_norm = _norm_text(query)
    if len(q_norm) < 2:
        return None
    q_tokens = q_norm.split()

    for cand in tab_candidates:
        c_name = _norm_text(cand.get("name", ""))
        c_url = str(cand.get("url") or "").strip()
        if not c_url:
            continue
        if q_norm == c_name or q_norm in c_name or (c_name and c_name in q_norm):
            return cand

    counts: dict[str, dict] = {}
    for it in items[:20]:
        ch_url = str(it.get("channel_url") or "").strip()
        ch_name = str(it.get("artist") or "").strip()
        if not ch_url or not ch_name:
            continue
        entry = counts.setdefault(
            ch_url,
            {"name": ch_name, "url": ch_url, "id": str(it.get("channel_id") or ""), "hits": 0},
        )
        entry["hits"] += 1

    best: dict | None = None
    best_score = 0
    for cand in counts.values():
        c_norm = _norm_text(cand["name"])
        if not c_norm:
            continue
        score = 0
        if q_norm == c_norm:
            score = 100 + cand["hits"] * 5
        elif len(q_tokens) <= 4 and (q_norm in c_norm or c_norm in q_norm):
            score = 60 + cand["hits"] * 5
        elif cand["hits"] >= 3 and all(tok in c_norm for tok in q_tokens[:2]):
            score = 40 + cand["hits"] * 5
        if score > best_score:
            best_score = score
            best = {"name": cand["name"], "url": cand["url"], "id": cand["id"]}
    return best if best_score >= 60 else None


def _search_yt_family_detailed(
    query: str,
    limit: int,
    is_music: bool,
    offset: int = 0,
) -> tuple[list[dict], bool, dict | None]:
    if not ensure_ytdlp_installed():
        return [], False, None
    import yt_dlp

    q = query.strip()
    safe_limit = 40 if int(limit or 0) <= 0 else max(1, int(limit))
    safe_offset = max(0, int(offset))

    if q.startswith("@") and " " not in q and len(q) >= 2:
        try:
            ch_items, ch_more, ch_meta = _fetch_yt_tab_entries(
                f"https://www.youtube.com/{q}/videos",
                limit=safe_limit,
                offset=safe_offset,
                is_music=is_music,
            )
            if ch_items:
                return ch_items, ch_more, ch_meta
        except Exception:
            pass

    search_term = f"{q} audio" if (is_music and not q.startswith("@")) else q
    start = safe_offset + 1
    end = safe_offset + safe_limit + 1
    ydl_opts = _base_ytdlp_opts(timeout=12)
    ydl_opts["extract_flat"] = "in_playlist"
    ydl_opts["playliststart"] = start
    ydl_opts["playlistend"] = end
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(f"ytsearch{end}:{search_term}", download=False)

    entries = info.get("entries") if isinstance(info, dict) else []
    raw_entries = list(entries or [])
    has_more = len(raw_entries) > safe_limit

    results: list[dict] = []
    tab_candidates: list[dict] = []
    seen_ids: set[str] = set()

    for e in raw_entries[:safe_limit]:
        if not isinstance(e, dict):
            continue
        raw_url = str(e.get("url") or e.get("webpage_url") or "").strip()
        if raw_url and _is_youtube_channel_url(raw_url):
            tab_candidates.append(
                {
                    "name": str(e.get("title") or e.get("channel") or e.get("uploader") or "").strip(),
                    "url": raw_url,
                    "id": str(e.get("channel_id") or e.get("id") or "").strip(),
                }
            )
            continue
        item = _yt_entry_to_item(e, is_music=is_music)
        if item and item["id"] not in seen_ids:
            seen_ids.add(item["id"])
            results.append(item)

    matched_channel = _find_matching_channel(q, results, tab_candidates)

    if safe_offset == 0 and matched_channel and matched_channel.get("url"):
        try:
            ch_target = min(max(safe_limit, 30), 60)
            ch_items, ch_more, ch_meta = _fetch_yt_tab_entries(
                matched_channel["url"],
                limit=ch_target,
                offset=0,
                is_music=is_music,
            )
            if ch_meta:
                matched_channel = ch_meta
            if ch_items:
                has_more = has_more or ch_more
                merged: list[dict] = []
                merged_ids: set[str] = set()
                top_search = results[:6]
                rest_search = results[6:]
                for batch in (top_search, ch_items, rest_search):
                    for it in batch:
                        vid = it.get("id", "")
                        if vid and vid not in merged_ids:
                            merged_ids.add(vid)
                            merged.append(it)
                max_merged = max(safe_limit, 60)
                results = merged[:max_merged]
                if len(merged) > max_merged:
                    has_more = True
        except Exception:
            pass

    return results, has_more, matched_channel


def _search_yt_family(query: str, limit: int, is_music: bool, offset: int = 0) -> list[dict]:
    items, _has_more, _channel = _search_yt_family_detailed(query, limit, is_music, offset=offset)
    return items


def _ytm_post_json(endpoint: str, payload: dict, timeout: int = 9) -> dict | None:
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        f"https://music.youtube.com/youtubei/v1/{endpoint}?prettyPrint=false",
        data=body,
        headers={
            "User-Agent": HTTP_UA,
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Origin": "https://music.youtube.com",
            "Referer": "https://music.youtube.com/",
            "Accept-Language": "es-419,es;q=0.9,en;q=0.8",
            "Accept-Encoding": "gzip",
            "Cookie": "CONSENT=YES+cb.20230531-04-p0.es+FX+908",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout, context=get_ssl_context()) as resp:
        raw_bytes = resp.read(5_000_000)
        enc = str(resp.headers.get("Content-Encoding") or "").lower()
    if "gzip" in enc:
        raw_bytes = gzip.decompress(raw_bytes)
    data = json.loads(raw_bytes.decode("utf-8", errors="replace"))
    return data if isinstance(data, dict) else None


def _ytm_parse_music_item_renderer(r: dict) -> dict | None:
    if not isinstance(r, dict):
        return None
    vid_id = str((r.get("playlistItemData") or {}).get("videoId") or "").strip()
    if not vid_id:
        ov_nav = (
            r.get("overlay", {})
            .get("musicItemThumbnailOverlayRenderer", {})
            .get("content", {})
            .get("musicPlayButtonRenderer", {})
            .get("playNavigationEndpoint", {})
        )
        vid_id = str((ov_nav.get("watchEndpoint") or {}).get("videoId") or "").strip()

    flex_cols = r.get("flexColumns") or []
    title = ""
    artist = ""
    album = ""
    dur_s = 0
    views_val = 0
    ch_id = ""
    ch_url = ""

    if flex_cols and isinstance(flex_cols[0], dict):
        title_col = (flex_cols[0].get("musicResponsiveListItemFlexColumnRenderer") or {}).get("text") or {}
        title = _yt_read_text(title_col)
        if not vid_id:
            for run in title_col.get("runs") or []:
                we = ((run or {}).get("navigationEndpoint") or {}).get("watchEndpoint") or {}
                if we.get("videoId"):
                    vid_id = str(we["videoId"]).strip()
                    break

    if not vid_id or not title:
        return None

    type_tokens = {"canción", "cancion", "song", "video", "vídeo", "álbum", "album", "single", "ep", "podcast"}
    meta_parts: list[str] = []
    for fc in flex_cols[1:]:
        if not isinstance(fc, dict):
            continue
        txt_obj = (fc.get("musicResponsiveListItemFlexColumnRenderer") or {}).get("text") or {}
        for run in txt_obj.get("runs") or []:
            if not isinstance(run, dict):
                continue
            be = (run.get("navigationEndpoint") or {}).get("browseEndpoint") or {}
            bid = str(be.get("browseId") or "").strip()
            if bid.startswith("UC") and not ch_id:
                ch_id = bid
                ch_url = f"https://www.youtube.com/channel/{bid}"
        raw_t = _yt_read_text(txt_obj)
        if raw_t:
            meta_parts.extend(p.strip() for p in re.split(r"\s*[•·|]\s*", raw_t) if p.strip())

    for fixed in r.get("fixedColumns") or []:
        if isinstance(fixed, dict):
            ft = _yt_read_text((fixed.get("musicResponsiveListItemFixedColumnRenderer") or {}).get("text"))
            parsed_d = _yt_parse_duration_text(ft)
            if parsed_d > 0 and dur_s == 0:
                dur_s = parsed_d

    for part in meta_parts:
        low = part.lower()
        if low in type_tokens:
            continue
        if re.match(r"^\d{1,2}:\d{2}(?::\d{2})?$", part):
            d_cand = _yt_parse_duration_text(part)
            if d_cand > 0 and dur_s == 0:
                dur_s = d_cand
            continue
        if any(tok in low for tok in ("reproduccion", "vista", "play", "view")) and re.search(r"\d", part):
            views_val = max(views_val, _yt_parse_count_text(part))
            continue
        if not artist:
            artist = part
        elif not album:
            album = part

    thumb_node = (r.get("thumbnail") or {}).get("musicThumbnailRenderer") or {}
    raw_thumbs = (thumb_node.get("thumbnail") or {}).get("thumbnails") or []
    thumb = _pick_best_thumbnail(
        {"thumbnails": raw_thumbs},
        f"https://i.ytimg.com/vi/{vid_id}/hqdefault.jpg",
        prefer_square=True,
    )
    thumb = _upgrade_ytm_cover_url(thumb, 544)

    item = _make_item(
        item_id=vid_id,
        title=title,
        artist=artist or "YouTube Music",
        album=album,
        url=f"https://music.youtube.com/watch?v={vid_id}",
        thumbnail=thumb,
        platform="yt_music",
        platform_name="YT Music",
        platform_color="#FF0033",
        kind="music",
        duration=dur_s,
        views=views_val,
    )
    if ch_id:
        item["channel_id"] = ch_id
    if ch_url:
        item["channel_url"] = ch_url
    return item


def _search_yt_music_native(query: str, limit: int = 40, offset: int = 0) -> tuple[list[dict], bool]:
    q = str(query or "").strip()
    if not q:
        return [], False
    safe_limit = 40 if int(limit or 0) <= 0 else max(1, min(80, int(limit)))
    safe_offset = max(0, int(offset))

    base_ctx = {
        "client": {
            "clientName": "WEB_REMIX",
            "clientVersion": "1.20261201.01.00",
            "hl": "es-419",
            "gl": "EC",
        }
    }
    items: list[dict] = []
    seen_ids: set[str] = set()
    # First request official Songs filter (original square album covers), then general for extra tracks/videos
    param_attempts = ("EgWKAQIIAWoMEAMQBBAJEAoQBRAREBA%3D", "")
    for params_val in param_attempts:
        if _SHUTTING_DOWN:
            break
        payload: dict = {"context": base_ctx, "query": q}
        if params_val:
            payload["params"] = params_val
        try:
            data = _ytm_post_json("search", payload, timeout=9)
        except Exception:
            continue
        if not data:
            continue
        stack = [data]
        while stack:
            node = stack.pop()
            if isinstance(node, dict):
                if "musicResponsiveListItemRenderer" in node and isinstance(node["musicResponsiveListItemRenderer"], dict):
                    it = _ytm_parse_music_item_renderer(node["musicResponsiveListItemRenderer"])
                    if it and it["id"] not in seen_ids:
                        seen_ids.add(it["id"])
                        items.append(it)
                    continue
                for v in node.values():
                    if isinstance(v, (dict, list)):
                        stack.append(v)
            elif isinstance(node, list):
                stack.extend(el for el in node if isinstance(el, (dict, list)))
        if len(items) >= safe_offset + safe_limit:
            break

    sliced = items[safe_offset : safe_offset + safe_limit]
    has_more = len(items) > (safe_offset + safe_limit)
    return sliced, has_more


def _fetch_ytm_next_native(video_id: str, limit: int = 24) -> list[dict]:
    vid = str(video_id or "").strip()
    if not vid:
        return []
    payload = {
        "context": {
            "client": {
                "clientName": "WEB_REMIX",
                "clientVersion": "1.20261201.01.00",
                "hl": "es-419",
                "gl": "EC",
            }
        },
        "videoId": vid,
        "playlistId": f"RDAMVM{vid}",
    }
    try:
        data = _ytm_post_json("next", payload, timeout=8)
    except Exception:
        return []
    if not data:
        return []
    items: list[dict] = []
    seen_ids: set[str] = {vid}
    stack = [data]
    while stack and len(items) < limit:
        node = stack.pop()
        if isinstance(node, dict):
            pvr = node.get("playlistPanelVideoRenderer")
            if isinstance(pvr, dict):
                v_id = str(pvr.get("videoId") or "").strip()
                title = _yt_read_text(pvr.get("title"))
                if v_id and title and v_id not in seen_ids:
                    seen_ids.add(v_id)
                    artist, ch_url, ch_id = _yt_extract_nav_channel(pvr.get("longBylineText") or pvr.get("shortBylineText"))
                    dur_s = _yt_parse_duration_text(_yt_read_text(pvr.get("lengthText")))
                    thumb = _pick_best_thumbnail(
                        pvr.get("thumbnail") if isinstance(pvr.get("thumbnail"), dict) else pvr,
                        f"https://i.ytimg.com/vi/{v_id}/hqdefault.jpg",
                        prefer_square=True,
                    )
                    thumb = _upgrade_ytm_cover_url(thumb, 544)
                    it = _make_item(
                        item_id=v_id,
                        title=title,
                        artist=artist or "YouTube Music",
                        url=f"https://music.youtube.com/watch?v={v_id}",
                        thumbnail=thumb,
                        platform="yt_music",
                        platform_name="YT Music",
                        platform_color="#FF0033",
                        kind="music",
                        duration=dur_s,
                    )
                    if ch_id:
                        it["channel_id"] = ch_id
                    if ch_url:
                        it["channel_url"] = ch_url
                    items.append(it)
                continue
            for v in node.values():
                if isinstance(v, (dict, list)):
                    stack.append(v)
        elif isinstance(node, list):
            stack.extend(el for el in node if isinstance(el, (dict, list)))
    return items


def _fetch_yt_watch_related_native(video_id: str, limit: int = 24) -> list[dict]:
    vid = str(video_id or "").strip()
    if not vid:
        return []
    try:
        page_html = _yt_http_get_html(f"https://www.youtube.com/watch?v={urllib.parse.quote(vid)}&hl=es-419", timeout=8)
    except Exception:
        return []
    init_data, _ = _yt_extract_initial_data(page_html)
    if not isinstance(init_data, dict):
        return []
    results = (
        init_data.get("contents", {})
        .get("twoColumnWatchNextResults", {})
        .get("secondaryResults", {})
        .get("secondaryResults", {})
        .get("results")
    )
    if not isinstance(results, list):
        return []

    items: list[dict] = []
    seen_ids: set[str] = {vid}
    for wrapper in results:
        if not isinstance(wrapper, dict) or len(items) >= limit:
            continue
        if isinstance(wrapper.get("compactVideoRenderer"), dict):
            cvr = wrapper["compactVideoRenderer"]
            v_id = str(cvr.get("videoId") or "").strip()
            title = _yt_read_text(cvr.get("title"))
            if not v_id or not title or v_id in seen_ids:
                continue
            seen_ids.add(v_id)
            artist, ch_url, ch_id = _yt_extract_nav_channel(cvr.get("longBylineText") or cvr.get("shortBylineText"))
            dur_s = _yt_parse_duration_text(_yt_read_text(cvr.get("lengthText")))
            views_txt = _yt_read_text(cvr.get("viewCountText")) or _yt_read_text(cvr.get("shortViewCountText"))
            thumb = _pick_best_thumbnail(cvr, f"https://i.ytimg.com/vi/{v_id}/hq720.jpg")
            it = _make_item(
                item_id=v_id,
                title=title,
                artist=artist,
                url=f"https://www.youtube.com/watch?v={v_id}",
                thumbnail=thumb,
                platform="youtube",
                platform_name="YouTube",
                platform_color="#FF0000",
                kind="video",
                duration=dur_s,
                views=_yt_parse_count_text(views_txt),
            )
            if ch_id:
                it["channel_id"] = ch_id
            if ch_url:
                it["channel_url"] = ch_url
            items.append(it)
        elif isinstance(wrapper.get("lockupViewModel"), dict):
            lv = wrapper["lockupViewModel"]
            v_id = str(lv.get("contentId") or "").strip()
            ctype = str(lv.get("contentType") or "").upper()
            if not v_id or "VIDEO" not in ctype or v_id in seen_ids:
                continue
            meta_vm = (lv.get("metadata") or {}).get("lockupMetadataViewModel") or {}
            title = _yt_read_text(meta_vm.get("title"))
            if not title:
                continue
            seen_ids.add(v_id)
            artist = ""
            views_val = 0
            rows = ((meta_vm.get("metadata") or {}).get("contentMetadataViewModel") or {}).get("metadataRows") or []
            for row in rows:
                for part in (row or {}).get("metadataParts") or []:
                    txt = _yt_read_text((part or {}).get("text"))
                    if not txt:
                        continue
                    low = txt.lower()
                    if any(k in low for k in ("vista", "view", "visualiz")):
                        views_val = max(views_val, _yt_parse_count_text(txt))
                    elif not artist and not any(k in low for k in ("hace", "ago", "stream", "estren")):
                        artist = txt
            thumb = _yt_pick_thumb_sources(lv.get("contentImage"), f"https://i.ytimg.com/vi/{v_id}/hq720.jpg")
            items.append(
                _make_item(
                    item_id=v_id,
                    title=title,
                    artist=artist,
                    url=f"https://www.youtube.com/watch?v={v_id}",
                    thumbnail=thumb,
                    platform="youtube",
                    platform_name="YouTube",
                    platform_color="#FF0000",
                    kind="video",
                    duration=0,
                    views=views_val,
                )
            )
    return items


_AFFINITY_LOCK = threading.Lock()
_AFFINITY_CACHE: tuple[float, set[str], set[str], set[str]] = (0.0, set(), set(), set())


def _load_user_affinity_profile() -> tuple[set[str], set[str], set[str]]:
    global _AFFINITY_CACHE
    try:
        mtime = LIBRARY_FILE.stat().st_mtime if LIBRARY_FILE.is_file() else 0.0
    except OSError:
        return set(), set(), set()
    with _AFFINITY_LOCK:
        if mtime > 0.0 and _AFFINITY_CACHE[0] == mtime:
            return _AFFINITY_CACHE[1], _AFFINITY_CACHE[2], _AFFINITY_CACHE[3]
    watched_ids: set[str] = set()
    fav_artists: set[str] = set()
    sub_channels: set[str] = set()
    try:
        if LIBRARY_FILE.is_file():
            raw = json.loads(LIBRARY_FILE.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for it in (raw.get("history") or [])[:40]:
                    if isinstance(it, dict):
                        if it.get("id"):
                            watched_ids.add(str(it["id"]).lower())
                        a_norm = _norm_text(it.get("artist") or "")
                        if len(a_norm) >= 2:
                            fav_artists.add(a_norm)
                for it in (raw.get("favorites") or [])[:60]:
                    if isinstance(it, dict):
                        a_norm = _norm_text(it.get("artist") or "")
                        if len(a_norm) >= 2:
                            fav_artists.add(a_norm)
                for ch in (raw.get("channels") or [])[:80]:
                    if isinstance(ch, dict):
                        c_url = _normalize_channel_base_url(str(ch.get("url") or "")).lower()
                        if c_url:
                            sub_channels.add(c_url)
                        c_name = _norm_text(ch.get("name") or "")
                        if len(c_name) >= 2:
                            fav_artists.add(c_name)
    except Exception:
        pass
    with _AFFINITY_LOCK:
        _AFFINITY_CACHE = (mtime, watched_ids, fav_artists, sub_channels)
    return watched_ids, fav_artists, sub_channels


def _rank_items_youtube_style(
    items: list[dict],
    query: str = "",
    is_music: bool = False,
    is_related: bool = False,
) -> list[dict]:
    if len(items) <= 1:
        return items

    watched_ids, fav_artists, sub_channels = _load_user_affinity_profile()
    q_norm = _norm_text(query)
    q_tokens = [t for t in q_norm.split() if len(t) >= 2]
    is_creator_search = False
    if q_norm:
        artist_hits = sum(
            1 for it in items[:12]
            if q_norm in _norm_text(it.get("artist") or "") or (_norm_text(it.get("artist") or "") in q_norm and len(_norm_text(it.get("artist") or "")) >= 3)
        )
        is_creator_search = artist_hits >= 4

    deduped: list[dict] = []
    seen_title_keys: set[str] = set()
    scored: list[tuple[float, int, dict]] = []

    for idx, it in enumerate(items):
        if not isinstance(it, dict):
            continue
        title = str(it.get("title") or "")
        artist = str(it.get("artist") or "")
        t_norm = _norm_text(title)
        a_norm = _norm_text(artist)
        dur = int(it.get("duration") or 0)
        # Collapse near-identical duplicates across sources (same title + same creator/bucket)
        if not it.get("is_playlist") and t_norm:
            d_key = f"{t_norm[:48]}|{a_norm[:18]}|{dur // 5 if dur else 0}"
            if d_key in seen_title_keys:
                continue
            seen_title_keys.add(d_key)

        score = 0.0
        # Preserve mild original relevance ordering from the upstream engine
        score += max(0.0, 18.0 - idx * 0.45)

        if q_norm:
            if q_norm in t_norm:
                score += 22.0
                if t_norm.startswith(q_norm):
                    score += 6.0
            if q_norm in a_norm:
                score += 18.0
            if q_tokens:
                hits = sum(1 for tok in q_tokens if tok in t_norm or tok in a_norm)
                score += (hits / float(len(q_tokens))) * 16.0

        views = int(it.get("views") or 0)
        if views > 0:
            score += min(12.0, math.log10(max(10, views)) * 1.45)

        if is_music:
            thumb_low = str(it.get("thumbnail") or "").lower()
            if "googleusercontent.com" in thumb_low or "ggpht.com" in thumb_low:
                score += 10.0
            if it.get("album"):
                score += 4.0

        ch_url = _normalize_channel_base_url(str(it.get("channel_url") or "")).lower()
        if ch_url and ch_url in sub_channels:
            score += 9.0
        elif a_norm and a_norm in fav_artists:
            score += 6.0

        if is_related and str(it.get("id") or "").lower() in watched_ids:
            score -= 18.0

        deduped.append(it)
        scored.append((score, -idx, it))

    scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
    ordered = [x[2] for x in scored]

    if is_creator_search or len(ordered) <= 6:
        return ordered

    # Anti-monopoly creator diversity pass (keeps top matches strong while avoiding 6+ consecutive same-artist cards)
    final: list[dict] = []
    deferred: list[dict] = []
    recent_artists: list[str] = []
    for it in ordered:
        a_key = _norm_text(it.get("artist") or "")
        if a_key and recent_artists[-2:].count(a_key) >= 2:
            deferred.append(it)
            continue
        final.append(it)
        recent_artists.append(a_key)
    final.extend(deferred)
    return final


def _search_soundcloud(query: str, limit: int, offset: int = 0) -> list[dict]:
    if not ensure_ytdlp_installed():
        return []
    import yt_dlp

    safe_limit = 40 if int(limit or 0) <= 0 else max(1, int(limit))
    safe_offset = max(0, int(offset))
    start = safe_offset + 1
    end = safe_offset + safe_limit
    ydl_opts = _base_ytdlp_opts(timeout=12)
    ydl_opts["extract_flat"] = "in_playlist"
    ydl_opts["playliststart"] = start
    ydl_opts["playlistend"] = end
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(f"scsearch{end}:{query}", download=False)
    entries = info.get("entries") if isinstance(info, dict) else []
    results = []
    for e in entries or []:
        if not isinstance(e, dict):
            continue
        url = str(e.get("webpage_url") or e.get("url") or "").strip()
        title = str(e.get("title") or "").strip()
        if not url or not title:
            continue
        results.append(
            _make_item(
                item_id=str(e.get("id") or ""),
                title=title,
                artist=str(e.get("uploader") or e.get("creator") or ""),
                url=url,
                thumbnail=_pick_best_thumbnail(e),
                platform="soundcloud",
                platform_name="SoundCloud",
                platform_color="#FF5500",
                kind="music",
                duration=e.get("duration"),
                views=e.get("view_count"),
            )
        )
    return results


def _search_deezer(query: str, limit: int, offset: int = 0) -> list[dict]:
    q = urllib.parse.quote(query)
    safe_limit = 40 if int(limit or 0) <= 0 else max(1, int(limit))
    safe_offset = max(0, int(offset))
    data = _http_get_json(f"https://api.deezer.com/search?q={q}&limit={safe_limit}&index={safe_offset}")
    results = []
    for row in data.get("data") or []:
        if not isinstance(row, dict):
            continue
        title = str(row.get("title") or "").strip()
        if not title:
            continue
        artist_obj = row.get("artist") if isinstance(row.get("artist"), dict) else {}
        album_obj = row.get("album") if isinstance(row.get("album"), dict) else {}
        artist = str(artist_obj.get("name") or "").strip()
        album = str(album_obj.get("title") or "").strip()
        thumb = str(
            album_obj.get("cover_xl")
            or album_obj.get("cover_big")
            or album_obj.get("cover_medium")
            or album_obj.get("cover")
            or ""
        )
        link = str(row.get("link") or "").strip()
        preview = str(row.get("preview") or "").strip()
        dl_query = f"ytsearch1:{artist} {title} audio".strip()
        results.append(
            _make_item(
                item_id=f"dz_{row.get('id', '')}",
                title=title,
                artist=artist,
                album=album,
                url=link,
                thumbnail=thumb,
                platform="deezer",
                platform_name="Deezer",
                platform_color="#A238FF",
                kind="music",
                duration=row.get("duration"),
                stream_direct=preview,
                download_query=dl_query,
            )
        )
    return results


def _search_itunes(query: str, limit: int, offset: int = 0) -> list[dict]:
    q = urllib.parse.quote_plus(query)
    safe_limit = 40 if int(limit or 0) <= 0 else max(1, int(limit))
    safe_offset = max(0, int(offset))
    fetch_count = min(200, safe_offset + safe_limit)
    data = _http_get_json(f"https://itunes.apple.com/search?term={q}&media=music&limit={fetch_count}")
    raw_rows = list(data.get("results") or [])
    results = []
    for row in raw_rows[safe_offset : safe_offset + safe_limit]:
        if not isinstance(row, dict):
            continue
        title = str(row.get("trackName") or row.get("collectionName") or "").strip()
        if not title:
            continue
        artist = str(row.get("artistName") or "").strip()
        album = str(row.get("collectionName") or "").strip()
        art = str(row.get("artworkUrl100") or "").replace("100x100bb", "600x600bb")
        try:
            dur_s = int(row.get("trackTimeMillis") or 0) // 1000
        except (TypeError, ValueError):
            dur_s = 0
        preview = str(row.get("previewUrl") or "").strip()
        link = str(row.get("trackViewUrl") or "").strip()
        dl_query = f"ytsearch1:{artist} {title} audio".strip()
        results.append(
            _make_item(
                item_id=f"it_{row.get('trackId', '')}",
                title=title,
                artist=artist,
                album=album,
                url=link,
                thumbnail=art,
                platform="itunes",
                platform_name="iTunes",
                platform_color="#FA243C",
                kind="music",
                duration=dur_s,
                stream_direct=preview,
                download_query=dl_query,
            )
        )
    return results


def _search_dailymotion(query: str, limit: int, offset: int = 0) -> tuple[list[dict], bool]:
    q = urllib.parse.quote_plus(query)
    safe_limit = 40 if int(limit or 0) <= 0 else max(1, min(100, int(limit)))
    safe_offset = max(0, int(offset))
    page = (safe_offset // safe_limit) + 1
    fields = "id,title,duration,views_total,thumbnail_720_url,thumbnail_480_url,url,owner.screenname,owner.avatar_120_url"
    data = _http_get_json(
        f"https://api.dailymotion.com/videos?search={q}&limit={safe_limit}&page={page}&fields={fields}",
        timeout=10,
    )
    rows = data.get("list") if isinstance(data, dict) else []
    results: list[dict] = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        vid_id = str(row.get("id") or "").strip()
        title = str(row.get("title") or "").strip()
        url = str(row.get("url") or (f"https://www.dailymotion.com/video/{vid_id}" if vid_id else "")).strip()
        if not title or not url:
            continue
        thumb = str(row.get("thumbnail_720_url") or row.get("thumbnail_480_url") or "").strip()
        artist = str(row.get("owner.screenname") or "").strip()
        item = _make_item(
            item_id=f"dm_{vid_id}",
            title=title,
            artist=artist,
            url=url,
            thumbnail=thumb,
            platform="dailymotion",
            platform_name="Dailymotion",
            platform_color="#0066DC",
            kind="video",
            duration=row.get("duration") or 0,
            views=row.get("views_total") or 0,
        )
        av = str(row.get("owner.avatar_120_url") or "").strip()
        if av:
            item["channel_avatar"] = av
        results.append(item)
    return results, bool(isinstance(data, dict) and data.get("has_more"))


def _search_radio(query: str, limit: int, offset: int = 0) -> tuple[list[dict], bool]:
    q = urllib.parse.quote(query.strip())
    safe_limit = 40 if int(limit or 0) <= 0 else max(1, min(100, int(limit)))
    safe_offset = max(0, int(offset))
    fetch = safe_limit + 1
    mirrors = (
        "https://de1.api.radio-browser.info",
        "https://nl1.api.radio-browser.info",
        "https://at1.api.radio-browser.info",
    )
    rows = None
    last_err = None
    for host in mirrors:
        try:
            url = (
                f"{host}/json/stations/search?name={q}&limit={fetch}&offset={safe_offset}"
                "&hidebroken=true&order=clickcount&reverse=true"
            )
            data = _http_get_json(url, timeout=8)
            if isinstance(data, list):
                rows = data
                break
        except Exception as exc:
            last_err = exc
            continue
    if rows is None:
        if last_err:
            raise last_err
        return [], False

    has_more = len(rows) > safe_limit
    results: list[dict] = []
    for row in rows[:safe_limit]:
        if not isinstance(row, dict):
            continue
        name = str(row.get("name") or "").strip()
        stream_url = str(row.get("url_resolved") or row.get("url") or "").strip()
        if not name or not stream_url.startswith(("http://", "https://")):
            continue
        country = str(row.get("country") or "").strip()
        codec = str(row.get("codec") or "").upper()
        bitrate = int(row.get("bitrate") or 0)
        info_parts = [p for p in (country, f"{codec} {bitrate}kbps".strip() if (codec or bitrate) else "") if p]
        artist = " · ".join(info_parts) or "Radio en vivo"
        thumb = str(row.get("favicon") or "").strip()
        if not thumb.startswith(("http://", "https://")):
            thumb = ""
        results.append(
            _make_item(
                item_id=f"rb_{row.get('stationuuid', '')}",
                title=name,
                artist=artist,
                album=str(row.get("tags") or "")[:60],
                url=stream_url,
                thumbnail=thumb,
                platform="radio",
                platform_name="Radio",
                platform_color="#00A896",
                kind="music",
                duration=0,
                views=row.get("clickcount") or 0,
                stream_direct=stream_url,
                downloadable=False,
            )
        )
    return results, has_more


def _search_audius(query: str, limit: int, offset: int = 0) -> tuple[list[dict], bool]:
    q = urllib.parse.quote_plus(query.strip())
    safe_limit = 40 if int(limit or 0) <= 0 else max(1, min(100, int(limit)))
    safe_offset = max(0, int(offset))
    fetch = safe_limit + 1
    hosts = ("https://api.audius.co", "https://discoveryprovider.audius.co")
    rows = None
    used_host = hosts[0]
    last_err = None
    for host in hosts:
        try:
            data = _http_get_json(
                f"{host}/v1/tracks/search?query={q}&limit={fetch}&offset={safe_offset}&app_name=Niki",
                timeout=9,
            )
            if isinstance(data, dict) and isinstance(data.get("data"), list):
                rows = data["data"]
                used_host = host
                break
        except Exception as exc:
            last_err = exc
            continue
    if rows is None:
        if last_err:
            raise last_err
        return [], False

    has_more = len(rows) > safe_limit
    results: list[dict] = []
    for row in rows[:safe_limit]:
        if not isinstance(row, dict):
            continue
        tid = str(row.get("id") or "").strip()
        title = str(row.get("title") or "").strip()
        if not tid or not title:
            continue
        user_obj = row.get("user") if isinstance(row.get("user"), dict) else {}
        artist = str(user_obj.get("name") or user_obj.get("handle") or "").strip()
        art_obj = row.get("artwork") if isinstance(row.get("artwork"), dict) else {}
        thumb = str(art_obj.get("480x480") or art_obj.get("1000x1000") or art_obj.get("150x150") or "").strip()
        permalink = str(row.get("permalink") or "").strip()
        page_url = f"https://audius.co{permalink}" if permalink.startswith("/") else (permalink or f"{used_host}/v1/tracks/{tid}/stream")
        stream_url = f"{used_host}/v1/tracks/{tid}/stream?app_name=Niki"
        item = _make_item(
            item_id=f"au_{tid}",
            title=title,
            artist=artist,
            album=str(row.get("genre") or ""),
            url=page_url,
            thumbnail=thumb,
            platform="audius",
            platform_name="Audius",
            platform_color="#CC0FE0",
            kind="music",
            duration=row.get("duration") or 0,
            views=row.get("play_count") or 0,
            stream_direct=stream_url,
        )
        pic_obj = user_obj.get("profile_picture") if isinstance(user_obj.get("profile_picture"), dict) else {}
        av = str(pic_obj.get("150x150") or pic_obj.get("480x480") or "").strip()
        if av:
            item["channel_avatar"] = av
        results.append(item)
    return results, has_more


def _search_mixcloud(query: str, limit: int, offset: int = 0) -> tuple[list[dict], bool]:
    q = urllib.parse.quote_plus(query.strip())
    safe_limit = 40 if int(limit or 0) <= 0 else max(1, min(60, int(limit)))
    safe_offset = max(0, int(offset))
    data = _http_get_json(
        f"https://api.mixcloud.com/search/?q={q}&type=cloudcast&limit={safe_limit}&offset={safe_offset}",
        timeout=10,
    )
    rows = data.get("data") if isinstance(data, dict) else []
    paging = data.get("paging") if isinstance(data, dict) and isinstance(data.get("paging"), dict) else {}
    has_more = bool(paging.get("next"))
    results: list[dict] = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        title = str(row.get("name") or "").strip()
        url = str(row.get("url") or "").strip()
        if not title or not url:
            continue
        user_obj = row.get("user") if isinstance(row.get("user"), dict) else {}
        artist = str(user_obj.get("name") or user_obj.get("username") or "").strip()
        pics = row.get("pictures") if isinstance(row.get("pictures"), dict) else {}
        thumb = str(pics.get("640wx640h") or pics.get("extra_large") or pics.get("large") or pics.get("medium") or "").strip()
        item = _make_item(
            item_id=f"mc_{hashlib.sha1(url.encode('utf-8')).hexdigest()[:12]}",
            title=title,
            artist=artist,
            url=url,
            thumbnail=thumb,
            platform="mixcloud",
            platform_name="Mixcloud",
            platform_color="#5000FF",
            kind="music",
            duration=row.get("audio_length") or 0,
            views=row.get("play_count") or 0,
        )
        u_pics = user_obj.get("pictures") if isinstance(user_obj.get("pictures"), dict) else {}
        av = str(u_pics.get("medium") or u_pics.get("thumbnail") or "").strip()
        if av:
            item["channel_avatar"] = av
        results.append(item)
    return results, has_more


def _search_archive(query: str, limit: int, offset: int = 0) -> tuple[list[dict], bool]:
    safe_limit = 40 if int(limit or 0) <= 0 else max(1, min(60, int(limit)))
    safe_offset = max(0, int(offset))
    page = (safe_offset // safe_limit) + 1
    q_expr = urllib.parse.quote_plus(f"mediatype:(audio OR movies) AND ({query.strip()})")
    url = (
        f"https://archive.org/advancedsearch.php?q={q_expr}"
        "&fl[]=identifier&fl[]=title&fl[]=creator&fl[]=mediatype&fl[]=downloads"
        f"&sort[]=downloads+desc&rows={safe_limit}&page={page}&output=json"
    )
    data = _http_get_json(url, timeout=12)
    resp_obj = data.get("response") if isinstance(data, dict) and isinstance(data.get("response"), dict) else {}
    docs = resp_obj.get("docs") or []
    num_found = int(resp_obj.get("numFound") or 0)
    has_more = (safe_offset + len(docs)) < num_found
    results: list[dict] = []
    for doc in docs:
        if not isinstance(doc, dict):
            continue
        ident = str(doc.get("identifier") or "").strip()
        title = str(doc.get("title") or ident).strip()
        if not ident or not title:
            continue
        creator = doc.get("creator") or ""
        if isinstance(creator, list):
            creator = ", ".join(str(x) for x in creator[:2])
        mtype = str(doc.get("mediatype") or "audio").lower()
        kind = "video" if mtype == "movies" else "music"
        results.append(
            _make_item(
                item_id=f"ia_{ident}",
                title=title,
                artist=str(creator or "Internet Archive").strip(),
                url=f"https://archive.org/details/{ident}",
                thumbnail=f"https://archive.org/services/img/{ident}",
                platform="archive",
                platform_name="Archive",
                platform_color="#455A64",
                kind=kind,
                duration=0,
                views=doc.get("downloads") or 0,
            )
        )
    return results, has_more


def _search_peertube(query: str, limit: int, offset: int = 0) -> tuple[list[dict], bool]:
    q = urllib.parse.quote_plus(query.strip())
    safe_limit = 40 if int(limit or 0) <= 0 else max(1, min(60, int(limit)))
    safe_offset = max(0, int(offset))
    data = _http_get_json(
        f"https://sepiasearch.org/api/v1/search/videos?search={q}&count={safe_limit}&start={safe_offset}",
        timeout=10,
    )
    rows = data.get("data") if isinstance(data, dict) else []
    total = int(data.get("total") or 0) if isinstance(data, dict) else 0
    has_more = (safe_offset + len(rows or [])) < total
    results: list[dict] = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        title = str(row.get("name") or "").strip()
        url = str(row.get("url") or "").strip()
        if not title or not url:
            continue
        ch_obj = row.get("channel") if isinstance(row.get("channel"), dict) else {}
        artist = str(ch_obj.get("displayName") or ch_obj.get("name") or "").strip()
        thumb = str(row.get("thumbnailUrl") or "").strip()
        item = _make_item(
            item_id=f"pt_{row.get('uuid') or row.get('id') or ''}",
            title=title,
            artist=artist,
            url=url,
            thumbnail=thumb,
            platform="peertube",
            platform_name="PeerTube",
            platform_color="#F1680D",
            kind="video",
            duration=row.get("duration") or 0,
            views=row.get("views") or 0,
        )
        ch_av = ch_obj.get("avatar") if isinstance(ch_obj.get("avatar"), dict) else {}
        if ch_av.get("url"):
            item["channel_avatar"] = str(ch_av["url"])
        results.append(item)
    return results, has_more


def _search_podcasts(query: str, limit: int, offset: int = 0) -> tuple[list[dict], bool]:
    q = urllib.parse.quote_plus(query.strip())
    safe_limit = 40 if int(limit or 0) <= 0 else max(1, min(100, int(limit)))
    safe_offset = max(0, int(offset))
    fetch_count = min(200, safe_offset + safe_limit + 1)
    data = _http_get_json(
        f"https://itunes.apple.com/search?term={q}&media=podcast&entity=podcastEpisode&limit={fetch_count}",
        timeout=10,
    )
    raw_rows = list((data or {}).get("results") or [])
    sliced = raw_rows[safe_offset : safe_offset + safe_limit]
    has_more = len(raw_rows) > (safe_offset + safe_limit)
    results: list[dict] = []
    for row in sliced:
        if not isinstance(row, dict):
            continue
        title = str(row.get("trackName") or "").strip()
        ep_url = str(row.get("episodeUrl") or "").strip()
        if not title or not ep_url.startswith(("http://", "https://")):
            continue
        artist = str(row.get("collectionName") or row.get("artistName") or "Podcast").strip()
        thumb = str(row.get("artworkUrl600") or row.get("artworkUrl160") or "").strip()
        try:
            dur_s = int(row.get("trackTimeMillis") or 0) // 1000
        except (TypeError, ValueError):
            dur_s = 0
        results.append(
            _make_item(
                item_id=f"pod_{row.get('trackId', '')}",
                title=title,
                artist=artist,
                album=artist,
                url=str(row.get("trackViewUrl") or ep_url),
                thumbnail=thumb,
                platform="podcasts",
                platform_name="Podcasts",
                platform_color="#8E44AD",
                kind="music",
                duration=dur_s,
                stream_direct=ep_url,
            )
        )
    return results, has_more


def _is_tiktok_url(url: str) -> bool:
    clean = str(url or "").strip().lower()
    if not clean.startswith(("http://", "https://")):
        return False
    host = urllib.parse.urlparse(clean).netloc.lower()
    return host == "tiktok.com" or host.endswith(".tiktok.com")


def _is_tiktok_user_url(url: str) -> bool:
    if not _is_tiktok_url(url):
        return False
    parsed = urllib.parse.urlparse(url.strip())
    path = parsed.path.rstrip("/")
    parts = [p for p in path.split("/") if p]
    return len(parts) == 1 and parts[0].startswith("@")


def _tikwm_abs_url(raw_url: str) -> str:
    u = str(raw_url or "").strip()
    if not u:
        return ""
    if u.startswith(("http://", "https://")):
        return u
    if u.startswith("/"):
        return f"https://www.tikwm.com{u}"
    return ""


def _tikwm_row_to_item(row: dict) -> dict | None:
    if not isinstance(row, dict):
        return None
    vid_id = str(row.get("video_id") or row.get("id") or "").strip()
    if not vid_id:
        return None
    author_obj = row.get("author") if isinstance(row.get("author"), dict) else {}
    unique_id = str(author_obj.get("unique_id") or "").strip().lstrip("@")
    nickname = str(author_obj.get("nickname") or unique_id or "TikTok").strip()
    title = str(row.get("title") or "").strip() or f"Video de {nickname}"
    play_url = _tikwm_abs_url(row.get("hdplay") or row.get("play") or "")
    audio_url = _tikwm_abs_url(row.get("music") or "")
    cover = _tikwm_abs_url(row.get("cover") or row.get("origin_cover") or row.get("ai_dynamic_cover") or "")
    avatar = _tikwm_abs_url(author_obj.get("avatar") or "")
    page_url = (
        f"https://www.tiktok.com/@{unique_id}/video/{vid_id}"
        if unique_id
        else f"https://www.tiktok.com/video/{vid_id}"
    )
    item = _make_item(
        item_id=f"tt_{vid_id}",
        title=title,
        artist=f"@{unique_id}" if unique_id else nickname,
        url=page_url,
        thumbnail=cover,
        platform="tiktok",
        platform_name="TikTok",
        platform_color="#FE2C55",
        kind="video",
        duration=row.get("duration") or 0,
        views=row.get("play_count") or row.get("digg_count") or 0,
        stream_direct=play_url,
        download_query=page_url,
    )
    if unique_id:
        item["channel_id"] = unique_id
        item["channel_url"] = f"https://www.tiktok.com/@{unique_id}"
    if avatar:
        item["channel_avatar"] = avatar
    if audio_url:
        item["audio_direct"] = audio_url
    return item


_CURL_CFFI_LOCK = threading.Lock()
_CURL_CFFI_TRIED = False
_TIKWM_STATE_LOCK = threading.Lock()
_TIKWM_DEAD_UNTIL = 0.0
_TIKTOK_VIDEO_URL_RE = re.compile(
    r"https?://(?:www\.|m\.)?tiktok\.com/@([A-Za-z0-9._-]+)/video/(\d{12,25})",
    re.IGNORECASE,
)


def _has_curl_cffi() -> bool:
    try:
        return importlib.util.find_spec("curl_cffi") is not None
    except Exception:
        return "curl_cffi" in sys.modules


def _ensure_curl_cffi() -> bool:
    global _CURL_CFFI_TRIED
    if _has_curl_cffi():
        return True
    if is_frozen() or _SHUTTING_DOWN:
        return False
    with _CURL_CFFI_LOCK:
        if _has_curl_cffi():
            return True
        if _CURL_CFFI_TRIED:
            return False
        _CURL_CFFI_TRIED = True
        try:
            print("[Niki] Instalando curl_cffi para compatibilidad TLS con TikTok...")
            kwargs = {"capture_output": True, "text": True, "timeout": 90}
            kwargs.update(win_silent_subprocess_kwargs())
            proc = subprocess.run(
                [sys.executable, "-m", "pip", "install", "--upgrade", "--progress-bar", "off", "curl_cffi"],
                **kwargs,
            )
            if proc.returncode == 0:
                importlib.invalidate_caches()
                return _has_curl_cffi()
        except Exception:
            pass
    return False


def _tikwm_fetch_via_cffi(api_url: str, headers: dict, timeout: int = 10):
    from curl_cffi import requests as _cffi_req

    parts = urllib.parse.urlsplit(api_url)
    base_url = urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
    form_data = dict(urllib.parse.parse_qsl(parts.query, keep_blank_values=True))

    sess = _cffi_req.Session(impersonate="chrome")
    try:
        try:
            sess.get("https://www.tikwm.com/", timeout=5)
        except Exception:
            pass

        last_err: Exception | None = None
        for method in ("GET", "POST"):
            try:
                if method == "GET":
                    resp = sess.get(api_url, headers=headers, timeout=timeout)
                else:
                    post_headers = dict(headers)
                    post_headers["Content-Type"] = "application/x-www-form-urlencoded; charset=UTF-8"
                    resp = sess.post(base_url, data=form_data, headers=post_headers, timeout=timeout)
                if resp.status_code == 200:
                    return resp.json()
                last_err = RuntimeError(f"HTTP Error {resp.status_code}")
                if resp.status_code == 403 and method == "GET":
                    continue
            except Exception as exc:
                last_err = exc
        if last_err is not None:
            raise last_err
        raise RuntimeError("Sin respuesta de TikWM.")
    finally:
        try:
            sess.close()
        except Exception:
            pass


def _tikwm_get_json(api_url: str, timeout: int = 10):
    global _TIKWM_DEAD_UNTIL
    with _TIKWM_STATE_LOCK:
        if time.monotonic() < _TIKWM_DEAD_UNTIL:
            raise RuntimeError("TikWM en enfriamiento tras HTTP 403")

    headers = {
        "User-Agent": HTTP_UA,
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "Accept-Language": "es-419,es;q=0.9,en;q=0.8",
        "Origin": "https://www.tikwm.com",
        "Referer": "https://www.tikwm.com/",
        "X-Requested-With": "XMLHttpRequest",
        "Sec-Fetch-Dest": "empty",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Site": "same-origin",
    }

    if _has_curl_cffi():
        try:
            return _tikwm_fetch_via_cffi(api_url, headers, timeout=timeout)
        except Exception as exc:
            if "403" in str(exc):
                with _TIKWM_STATE_LOCK:
                    _TIKWM_DEAD_UNTIL = time.monotonic() + 300.0
                print("[Niki] TikWM devolvio 403 con curl_cffi; usando buscador web + oEmbed oficial de TikTok.")
            raise

    last_exc: Exception | None = None
    try:
        req_headers = dict(headers)
        req_headers["Accept-Encoding"] = "gzip"
        req = urllib.request.Request(api_url, headers=req_headers)
        with urllib.request.urlopen(req, timeout=timeout, context=get_ssl_context()) as resp:
            raw_bytes = resp.read(10_000_000)
            encoding = str(resp.headers.get("Content-Encoding") or "").lower()
        if "gzip" in encoding:
            raw_bytes = gzip.decompress(raw_bytes)
        return json.loads(raw_bytes.decode("utf-8", errors="replace"))
    except Exception as exc:
        last_exc = exc

    if _ensure_curl_cffi():
        try:
            return _tikwm_fetch_via_cffi(api_url, headers, timeout=timeout)
        except Exception as exc:
            if "403" in str(exc):
                with _TIKWM_STATE_LOCK:
                    _TIKWM_DEAD_UNTIL = time.monotonic() + 300.0
                print("[Niki] TikWM devolvio 403 con curl_cffi; usando buscador web + oEmbed oficial de TikTok.")
            raise
    if last_exc is not None:
        raise last_exc
    raise RuntimeError("No se pudo conectar con TikTok.")


def _fetch_html_text(url: str, timeout: int = 8) -> str:
    if _has_curl_cffi():
        try:
            from curl_cffi import requests as _cffi_req
            resp = _cffi_req.get(
                url,
                headers={
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    "Accept-Language": "es-419,es;q=0.9,en;q=0.8",
                },
                impersonate="chrome",
                timeout=timeout,
            )
            if resp.status_code == 200 and resp.text:
                return resp.text
        except Exception:
            pass
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": HTTP_UA,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "es-419,es;q=0.9,en;q=0.8",
            "Accept-Encoding": "gzip",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout, context=get_ssl_context()) as resp:
        raw_bytes = resp.read(3_000_000)
        enc = str(resp.headers.get("Content-Encoding") or "").lower()
    if "gzip" in enc:
        raw_bytes = gzip.decompress(raw_bytes)
    return raw_bytes.decode("utf-8", errors="replace")


def _fetch_tiktok_meta_ytdlp(video_url: str, user_hint: str, vid_id: str) -> dict | None:
    if not ensure_ytdlp_installed():
        return None
    import yt_dlp

    ydl_opts = _base_ytdlp_opts(timeout=10)
    ydl_opts["noplaylist"] = True
    ydl_opts.pop("cookiefile", None)
    ydl_opts.pop("cookiesfrombrowser", None)
    ydl_opts.pop("extractor_args", None)
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(video_url, download=False)
    except Exception:
        return None
    if not isinstance(info, dict):
        return None
    unique_id = str(info.get("uploader") or info.get("creator") or user_hint or "").strip().lstrip("@")
    artist = f"@{unique_id}" if unique_id else "TikTok"
    raw_title = str(info.get("title") or info.get("description") or "").strip()
    title = raw_title if raw_title else f"Video de {artist}"
    thumb = _pick_best_thumbnail(info)
    page_url = str(info.get("webpage_url") or video_url)
    item = _make_item(
        item_id=f"tt_{info.get('id') or vid_id}",
        title=title,
        artist=artist,
        url=page_url,
        thumbnail=thumb,
        platform="tiktok",
        platform_name="TikTok",
        platform_color="#FE2C55",
        kind="video",
        duration=info.get("duration") or 0,
        views=info.get("view_count") or info.get("like_count") or 0,
        stream_direct="",
        download_query=page_url,
    )
    if unique_id:
        item["channel_id"] = unique_id
        item["channel_url"] = f"https://www.tiktok.com/@{unique_id}"
    return item


def _resolve_tiktok_playable_local(
    item: dict,
    video_url: str,
    ffmpeg_dir: str | None = None,
    audio_only: bool = False,
) -> tuple[str, str, str]:
    ensure_storage_dirs()
    STREAM_TMP_DIR.mkdir(parents=True, exist_ok=True)
    m_id = re.search(r"/video/(\d+)", str(video_url or ""))
    vid_key = m_id.group(1) if m_id else hashlib.sha1(str(video_url).encode("utf-8")).hexdigest()[:16]
    out_final = STREAM_TMP_DIR / f"tt_{vid_key}.mp4"
    title = str(item.get("title") or "TikTok")
    resolved_kind = "music" if audio_only else "video"

    if out_final.is_file():
        try:
            if out_final.stat().st_size > 20_000:
                return out_final.resolve().as_uri(), resolved_kind, title
        except OSError:
            pass

    if not ensure_ytdlp_installed():
        raise RuntimeError("No se pudo cargar yt-dlp para reproducir este video de TikTok.")
    import yt_dlp

    stem = f"tt_{vid_key}.{os.getpid()}.{threading.get_ident()}"
    outtmpl = str(STREAM_TMP_DIR / f"{stem}.%(ext)s")
    ydl_opts = _base_ytdlp_opts(timeout=15, ffmpeg_dir=ffmpeg_dir)
    ydl_opts["skip_download"] = False
    ydl_opts["noplaylist"] = True
    ydl_opts["overwrites"] = True
    ydl_opts["outtmpl"] = outtmpl
    ydl_opts["format"] = "best[vcodec^=avc1][ext=mp4]/best[ext=mp4]/best"
    ydl_opts.pop("cookiefile", None)
    ydl_opts.pop("cookiesfrombrowser", None)
    ydl_opts.pop("extractor_args", None)

    t0 = time.monotonic()
    produced: Path | None = None
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(video_url, download=True)
            if isinstance(info, dict):
                title = str(info.get("title") or title).strip() or title
                prep = ydl.prepare_filename(info)
                if prep and Path(prep).is_file():
                    produced = Path(prep)
        if produced is None:
            matches = [
                p for p in STREAM_TMP_DIR.glob(f"{stem}.*")
                if p.is_file() and p.suffix.lower() not in (".part", ".ytdl", ".tmp")
            ]
            if matches:
                matches.sort(key=lambda p: p.stat().st_size, reverse=True)
                produced = matches[0]
        if produced is not None and produced.is_file() and produced.stat().st_size > 20_000:
            target_final = out_final if produced.suffix.lower() == ".mp4" else STREAM_TMP_DIR / f"tt_{vid_key}{produced.suffix.lower()}"
            os.replace(produced, target_final)
            _cleanup_stream_tmp(keep_path=target_final)
            print(f"[Niki] TikTok listo en {time.monotonic() - t0:.2f}s ({target_final.stat().st_size / 1048576:.1f} MB)")
            return target_final.resolve().as_uri(), resolved_kind, title
        raise RuntimeError("No se pudo descargar el stream temporal de TikTok.")
    except Exception as exc:
        for junk in STREAM_TMP_DIR.glob(f"{stem}.*"):
            try:
                junk.unlink(missing_ok=True)
            except OSError:
                pass
        raise RuntimeError(f"No se pudo reproducir este TikTok ({str(exc)[:110]}).")


def _fetch_tiktok_oembed_item(video_url: str, user_hint: str, vid_id: str) -> dict | None:
    oembed_url = f"https://www.tiktok.com/oembed?url={urllib.parse.quote(video_url, safe='')}"
    data = None
    if _has_curl_cffi():
        try:
            from curl_cffi import requests as _cffi_req
            resp = _cffi_req.get(
                oembed_url,
                headers={"Accept": "application/json"},
                impersonate="chrome",
                timeout=6,
            )
            if resp.status_code == 200:
                data = resp.json()
        except Exception:
            data = None
    if not isinstance(data, dict):
        try:
            data = _http_get_json(oembed_url, timeout=6)
        except Exception:
            data = None

    title = ""
    unique_id = str(user_hint or "").strip().lstrip("@")
    author_name = ""
    thumb = ""
    ch_url = f"https://www.tiktok.com/@{unique_id}" if unique_id else ""

    if isinstance(data, dict):
        title = str(data.get("title") or "").strip()
        unique_id = str(data.get("author_unique_id") or unique_id).strip().lstrip("@")
        author_name = str(data.get("author_name") or "").strip()
        thumb = str(data.get("thumbnail_url") or "").strip()
        ch_url = str(data.get("author_url") or (f"https://www.tiktok.com/@{unique_id}" if unique_id else "")).strip()

    if not title or not thumb:
        yt_item = _fetch_tiktok_meta_ytdlp(video_url, unique_id or user_hint, vid_id)
        if yt_item is not None:
            if not yt_item.get("thumbnail") and thumb:
                yt_item["thumbnail"] = thumb
            if title and yt_item.get("title", "").startswith("Video de @"):
                yt_item["title"] = title
            return yt_item

    if not title and not thumb:
        return None

    artist = f"@{unique_id}" if unique_id else (author_name or "TikTok")
    item = _make_item(
        item_id=f"tt_{vid_id}",
        title=title or f"Video de {artist}",
        artist=artist,
        url=video_url,
        thumbnail=thumb,
        platform="tiktok",
        platform_name="TikTok",
        platform_color="#FE2C55",
        kind="video",
        duration=0,
        views=0,
        stream_direct="",
        download_query=video_url,
    )
    if unique_id:
        item["channel_id"] = unique_id
    if ch_url:
        item["channel_url"] = ch_url
    return item


_TT_URLS_CACHE_LOCK = threading.Lock()
_TT_URLS_CACHE: OrderedDict[str, tuple[float, list[tuple[str, str, str]], str]] = OrderedDict()
_TT_REHYDRATION_RE = re.compile(
    r'<script[^>]+id="__UNIVERSAL_DATA_FOR_REHYDRATION__"[^>]*>(.*?)</script>',
    re.DOTALL | re.IGNORECASE,
)
_PW_LOCK = threading.Lock()
_PW_INSTALL_TRIED = False
_PW_STATE_FILE = APP_DIR / "pw_state.json"
_PW_FEED_CACHE: OrderedDict[str, tuple[float, list[dict]]] = OrderedDict()
_PW_FEED_TTL_SECONDS = 180.0
_PW_PROFILE_DIR = APP_DIR / "tiktok_pw_profile"
_PW_INTERCEPT_PATHS = (
    "/api/recommend/item_list",
    "/api/explore/item_list",
    "/api/search/item/full",
    "/api/search/general/full",
    "/api/search/user/full",
    "/api/post/item_list",
)


def _pw_read_state() -> dict:
    try:
        if _PW_STATE_FILE.is_file():
            raw = json.loads(_PW_STATE_FILE.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return raw
    except Exception:
        pass
    return {}


def _pw_save_state(data: dict):
    try:
        ensure_storage_dirs()
        _atomic_write_text(_PW_STATE_FILE, json.dumps(data, ensure_ascii=False, indent=2))
    except Exception:
        pass


def _has_playwright() -> bool:
    try:
        return importlib.util.find_spec("playwright") is not None
    except Exception:
        return "playwright" in sys.modules


def _ensure_playwright_installed() -> bool:
    global _PW_INSTALL_TRIED
    if _has_playwright():
        return True
    if is_frozen() or _SHUTTING_DOWN:
        return False
    if _PW_INSTALL_TRIED:
        return False
    _PW_INSTALL_TRIED = True
    try:
        print("[Niki] Instalando playwright automáticamente (solo ocurre una vez)...")
        kwargs = {"capture_output": True, "text": True, "timeout": 180}
        kwargs.update(win_silent_subprocess_kwargs())
        proc = subprocess.run(
            [sys.executable, "-m", "pip", "install", "--upgrade", "--progress-bar", "off", "playwright"],
            **kwargs,
        )
        if proc.returncode == 0:
            importlib.invalidate_caches()
            ok = _has_playwright()
            if ok:
                print("[Niki] playwright instalado correctamente.")
            return ok
        print(f"[Niki] No se pudo instalar playwright: {(proc.stderr or '')[:140]}")
    except Exception as exc:
        print(f"[Niki] Error instalando playwright: {str(exc)[:120]}")
    return False


def _install_playwright_chromium() -> bool:
    if is_frozen() or _SHUTTING_DOWN or not _has_playwright():
        return False
    try:
        print("[Niki] Descargando Chromium para Playwright (solo ocurre una vez)...")
        kwargs = {"capture_output": True, "text": True, "timeout": 300}
        kwargs.update(win_silent_subprocess_kwargs())
        proc = subprocess.run(
            [sys.executable, "-m", "playwright", "install", "chromium"],
            **kwargs,
        )
        if proc.returncode == 0:
            print("[Niki] Chromium de Playwright listo.")
            return True
        print(f"[Niki] Error descargando Chromium: {(proc.stderr or '')[:140]}")
    except Exception as exc:
        print(f"[Niki] Error en playwright install chromium: {str(exc)[:120]}")
    return False


def _parse_tiktok_pw_item(node: dict) -> dict | None:
    if not isinstance(node, dict):
        return None
    if isinstance(node.get("item"), dict):
        node = node["item"]
    vid_id = str(node.get("id") or "").strip()
    author = node.get("author")
    video = node.get("video")
    if not (vid_id.isdigit() and 12 <= len(vid_id) <= 25 and isinstance(author, dict) and isinstance(video, dict)):
        return None
    unique_id = str(author.get("uniqueId") or author.get("unique_id") or "").strip().lstrip("@")
    if not unique_id:
        return None
    stats = node.get("stats") if isinstance(node.get("stats"), dict) else {}
    cover = str(
        video.get("cover")
        or video.get("originCover")
        or video.get("dynamicCover")
        or ""
    ).strip()
    avatar = str(
        author.get("avatarMedium")
        or author.get("avatarLarger")
        or author.get("avatarThumb")
        or ""
    ).strip()
    desc = str(node.get("desc") or "").strip() or f"Video de @{unique_id}"
    v_url = f"https://www.tiktok.com/@{unique_id}/video/{vid_id}"
    item = _make_item(
        item_id=f"tt_{vid_id}",
        title=desc,
        artist=f"@{unique_id}",
        url=v_url,
        thumbnail=cover,
        platform="tiktok",
        platform_name="TikTok",
        platform_color="#FE2C55",
        kind="video",
        duration=video.get("duration") or 0,
        views=stats.get("playCount") or stats.get("diggCount") or 0,
        stream_direct="",
        download_query=v_url,
    )
    item["channel_id"] = unique_id
    item["channel_url"] = f"https://www.tiktok.com/@{unique_id}"
    if avatar:
        item["channel_avatar"] = avatar
    return item


def _pw_open_context(pw_obj):
    launch_args = [
        "--disable-blink-features=AutomationControlled",
        "--no-sandbox",
        "--disable-dev-shm-usage",
        "--mute-audio",
    ]
    ensure_storage_dirs()
    _PW_PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    state = _pw_read_state()
    saved_ch = state.get("channel")
    candidates: list[str] = []
    if isinstance(saved_ch, str):
        candidates.append(saved_ch)
    if os.name == "nt":
        for ch in ("msedge", "chrome", ""):
            if ch not in candidates:
                candidates.append(ch)
    else:
        for ch in ("chrome", "msedge", ""):
            if ch not in candidates:
                candidates.append(ch)

    for ch in candidates:
        ctx_kwargs: dict = {
            "user_data_dir": str(_PW_PROFILE_DIR),
            "headless": True,
            "locale": "es-419",
            "viewport": {"width": 1280, "height": 800},
            "args": launch_args,
        }
        if ch:
            ctx_kwargs["channel"] = ch
        try:
            ctx = pw_obj.chromium.launch_persistent_context(**ctx_kwargs)
            if state.get("channel") != ch:
                state["channel"] = ch
                _pw_save_state(state)
                print(f"[Niki] Playwright listo (canal={ch or 'chromium'})")
            return None, ctx
        except Exception:
            try:
                br_kwargs: dict = {"headless": True, "args": launch_args}
                if ch:
                    br_kwargs["channel"] = ch
                browser = pw_obj.chromium.launch(**br_kwargs)
                ctx = browser.new_context(locale="es-419", viewport={"width": 1280, "height": 800})
                if state.get("channel") != ch:
                    state["channel"] = ch
                    _pw_save_state(state)
                    print(f"[Niki] Playwright listo (canal={ch or 'chromium'})")
                return browser, ctx
            except Exception:
                if ch == "" and _install_playwright_chromium():
                    try:
                        browser = pw_obj.chromium.launch(headless=True, args=launch_args)
                        ctx = browser.new_context(locale="es-419", viewport={"width": 1280, "height": 800})
                        state["channel"] = ""
                        _pw_save_state(state)
                        return browser, ctx
                    except Exception:
                        continue
                continue
    return None, None


def _extract_user_handles_from_payload(data: dict) -> list[str]:
    handles: list[str] = []
    if not isinstance(data, dict):
        return handles
    for key in ("user_list", "data"):
        arr = data.get(key)
        if not isinstance(arr, list):
            continue
        for entry in arr:
            if not isinstance(entry, dict):
                continue
            uinfo = entry.get("user_info") or (entry.get("user") if isinstance(entry.get("user"), dict) else None)
            if isinstance(uinfo, dict):
                uid = str(uinfo.get("unique_id") or uinfo.get("uniqueId") or "").strip().lstrip("@")
                if uid and uid.lower() not in [h.lower() for h in handles]:
                    handles.append(uid)
    return handles


def _pw_fetch_tiktok_items(
    mode: str,
    query: str = "",
    limit: int = 24,
    offset: int = 0,
) -> tuple[list[dict], bool]:
    if _SHUTTING_DOWN:
        return [], False
    q_clean = str(query or "").strip()
    cache_key = f"{mode}|{q_clean.lower()}"
    safe_limit = max(1, min(40, int(limit or 24)))
    safe_offset = max(0, int(offset))
    needed = safe_offset + safe_limit
    now = time.monotonic()

    with _PW_LOCK:
        cached = _PW_FEED_CACHE.get(cache_key)
        if cached is not None:
            ts, saved_items = cached
            if (now - ts) <= _PW_FEED_TTL_SECONDS and len(saved_items) >= needed:
                _PW_FEED_CACHE.move_to_end(cache_key)
                sliced = saved_items[safe_offset:needed]
                return sliced, len(saved_items) > needed
            if (now - ts) > _PW_FEED_TTL_SECONDS:
                _PW_FEED_CACHE.pop(cache_key, None)

        if not _ensure_playwright_installed():
            return [], False

        if mode == "foryou":
            target_url = "https://www.tiktok.com/foryou"
        elif mode == "user":
            handle = q_clean.lstrip("@")
            target_url = f"https://www.tiktok.com/@{urllib.parse.quote(handle)}"
        else:
            target_url = f"https://www.tiktok.com/search/video?q={urllib.parse.quote(q_clean)}"

        from playwright.sync_api import sync_playwright

        collected: list[dict] = []
        seen_ids: set[str] = set()
        hit_endpoints: list[str] = []
        matched_handles: list[str] = []
        dom_video_links: list[tuple[str, str, str]] = []
        page_title = ""
        api_seen_urls: list[str] = []
        t0 = time.monotonic()
        deadline = t0 + 18.0

        def _ingest_payload(data, src_url: str):
            if not isinstance(data, dict):
                return
            for h in _extract_user_handles_from_payload(data):
                if h.lower() not in [x.lower() for x in matched_handles]:
                    matched_handles.append(h)
            candidates = []
            if isinstance(data.get("itemList"), list):
                candidates.extend(data["itemList"])
            if isinstance(data.get("item_list"), list):
                candidates.extend(data["item_list"])
            if isinstance(data.get("data"), list):
                candidates.extend(data["data"])
            if not candidates:
                return
            before = len(collected)
            for raw in candidates:
                item = _parse_tiktok_pw_item(raw)
                if item and item["id"] not in seen_ids:
                    seen_ids.add(item["id"])
                    collected.append(item)
            if len(collected) > before:
                for ep in _PW_INTERCEPT_PATHS:
                    if ep in src_url and ep not in hit_endpoints:
                        hit_endpoints.append(ep)

        def _on_response(resp):
            try:
                u = resp.url
                if "tiktok.com/api/" in u and len(api_seen_urls) < 12:
                    short = u.split("?", 1)[0].split("tiktok.com", 1)[-1]
                    if short not in api_seen_urls:
                        api_seen_urls.append(f"{short}({resp.status})")
                if not any(ep in u for ep in _PW_INTERCEPT_PATHS):
                    return
                if resp.status != 200:
                    return
                ctype = str(resp.headers.get("content-type") or "").lower()
                if "json" not in ctype:
                    return
                _ingest_payload(resp.json(), u)
            except Exception:
                pass

        browser = None
        context = None
        try:
            with sync_playwright() as pw:
                browser, context = _pw_open_context(pw)
                if context is None:
                    return [], False
                context.add_init_script(
                    "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
                )
                page = context.pages[0] if context.pages else context.new_page()
                page.on("response", _on_response)
                try:
                    page.goto(target_url, wait_until="domcontentloaded", timeout=15000)
                except Exception:
                    pass

                scrolls = 0
                max_scrolls = 4
                while not _SHUTTING_DOWN and len(collected) < needed and time.monotonic() < deadline:
                    page.wait_for_timeout(1100)
                    if not page_title:
                        try:
                            page_title = str(page.title() or "")[:60]
                        except Exception:
                            pass
                    if not collected:
                        try:
                            raw_script = page.evaluate(
                                "() => { const el = document.getElementById('__UNIVERSAL_DATA_FOR_REHYDRATION__'); return el ? el.textContent : ''; }"
                            )
                            if raw_script:
                                root = json.loads(raw_script)
                                stack = [root]
                                while stack and len(collected) < needed:
                                    node = stack.pop()
                                    if isinstance(node, dict):
                                        it = _parse_tiktok_pw_item(node)
                                        if it and it["id"] not in seen_ids:
                                            seen_ids.add(it["id"])
                                            collected.append(it)
                                            continue
                                        for v in node.values():
                                            if isinstance(v, (dict, list)):
                                                stack.append(v)
                                    elif isinstance(node, list):
                                        stack.extend(x for x in node if isinstance(x, (dict, list)))
                        except Exception:
                            pass
                    if len(collected) < needed:
                        try:
                            dom_rows = page.evaluate(
                                """() => Array.from(document.querySelectorAll('a[href*="/video/"]')).slice(0, 40).map(a => {
                                    const img = a.querySelector('img');
                                    return [a.href || '', (img && (img.alt || '')) || a.innerText || '', (img && (img.currentSrc || img.src)) || ''];
                                })"""
                            )
                            for row in dom_rows or []:
                                if not isinstance(row, list) or len(row) < 3:
                                    continue
                                href, cap, thumb = str(row[0]), str(row[1]).strip(), str(row[2]).strip()
                                m = _TIKTOK_VIDEO_URL_RE.search(href)
                                if not m:
                                    continue
                                uid, vid = m.group(1), m.group(2)
                                if f"tt_{vid}" not in seen_ids and thumb.startswith("http"):
                                    seen_ids.add(f"tt_{vid}")
                                    it = _make_item(
                                        item_id=f"tt_{vid}",
                                        title=cap or f"Video de @{uid}",
                                        artist=f"@{uid}",
                                        url=f"https://www.tiktok.com/@{uid}/video/{vid}",
                                        thumbnail=thumb,
                                        platform="tiktok",
                                        platform_name="TikTok",
                                        platform_color="#FE2C55",
                                        kind="video",
                                        duration=0,
                                        views=0,
                                        stream_direct="",
                                        download_query=f"https://www.tiktok.com/@{uid}/video/{vid}",
                                    )
                                    it["channel_id"] = uid
                                    it["channel_url"] = f"https://www.tiktok.com/@{uid}"
                                    collected.append(it)
                                    if "dom" not in hit_endpoints:
                                        hit_endpoints.append("dom")
                                elif not any(x[2] == vid for x in dom_video_links):
                                    dom_video_links.append((f"https://www.tiktok.com/@{uid}/video/{vid}", uid, vid))
                        except Exception:
                            pass
                    if len(collected) >= needed or scrolls >= max_scrolls:
                        break
                    scrolls += 1
                    try:
                        page.evaluate("window.scrollBy(0, 1800);")
                    except Exception:
                        break

                # Fallback inside the SAME real Edge session using Bing if TikTok search hit captcha/login wall
                if not collected and mode == "search" and not matched_handles and not _SHUTTING_DOWN:
                    try:
                        bing_q = urllib.parse.quote_plus(f"site:tiktok.com {q_clean}")
                        page.goto(f"https://www.bing.com/search?q={bing_q}&count=20", wait_until="domcontentloaded", timeout=10000)
                        page.wait_for_timeout(900)
                        bing_html = page.content()
                        dom_video_links.extend(_extract_tiktok_links_from_html(bing_html))
                        if dom_video_links and "bing_edge" not in hit_endpoints:
                            hit_endpoints.append("bing_edge")
                    except Exception:
                        pass
        except Exception as exc:
            print(f"[Niki] Playwright TikTok aviso: {str(exc)[:110]}")
        finally:
            if context is not None:
                try:
                    context.close()
                except Exception:
                    pass
            if browser is not None:
                try:
                    browser.close()
                except Exception:
                    pass

        if not collected and matched_handles:
            try:
                u_items, u_more = _search_tiktok_user_ytdlp(matched_handles[0], max(24, safe_limit), offset=safe_offset)
                if u_items:
                    print(f"[Niki] Playwright detecto creador @{matched_handles[0]} -> {len(u_items)} videos")
                    return u_items, u_more
            except Exception:
                pass

        if not collected and dom_video_links:
            seen_u: dict[str, int] = {}
            for _u, uid, _vid in dom_video_links:
                seen_u[uid.lower()] = seen_u.get(uid.lower(), 0) + 1
            if seen_u:
                top_u, top_c = max(seen_u.items(), key=lambda kv: kv[1])
                if top_c >= 2:
                    try:
                        u_items, u_more = _search_tiktok_user_ytdlp(top_u, max(24, safe_limit), offset=safe_offset)
                        if u_items:
                            print(f"[Niki] Playwright+Bing detecto @{top_u} -> {len(u_items)} videos")
                            return u_items, u_more
                    except Exception:
                        pass
            dedup_links: list[tuple[str, str, str]] = []
            seen_l: set[str] = set()
            for entry in dom_video_links:
                if entry[2] not in seen_l:
                    seen_l.add(entry[2])
                    dedup_links.append(entry)
            page_links = dedup_links[safe_offset : safe_offset + safe_limit]
            pool = ThreadPoolExecutor(max_workers=min(4, max(1, len(page_links))))
            try:
                for fut in [pool.submit(_fetch_tiktok_oembed_item, u, uid, vid) for (u, uid, vid) in page_links]:
                    if _SHUTTING_DOWN:
                        break
                    try:
                        it = fut.result(timeout=12)
                        if it and it["id"] not in seen_ids:
                            seen_ids.add(it["id"])
                            collected.append(it)
                    except Exception:
                        continue
            finally:
                pool.shutdown(wait=False, cancel_futures=True)

        if collected:
            _PW_FEED_CACHE[cache_key] = (time.monotonic(), list(collected))
            _PW_FEED_CACHE.move_to_end(cache_key)
            while len(_PW_FEED_CACHE) > 20:
                _PW_FEED_CACHE.popitem(last=False)
            ep_txt = ", ".join(hit_endpoints) if hit_endpoints else "hydration"
            print(
                f"[Niki] Playwright capturo {len(collected)} TikToks "
                f"en {time.monotonic() - t0:.2f}s ({ep_txt})"
            )
            sliced = collected[safe_offset:needed]
            has_more = (len(collected) > needed) or (mode == "foryou" and len(collected) >= safe_limit)
            return sliced, has_more

        print(
            f"[Niki] Playwright sin resultados | mode={mode} | title='{page_title}' "
            f"| apis={api_seen_urls} | dom_links={len(dom_video_links)} | handles={matched_handles[:3]}"
        )
        return [], False


def _extract_tiktok_links_from_html(page_html: str) -> list[tuple[str, str, str]]:
    if not page_html:
        return []
    decoded_parts = [page_html, html.unescape(page_html)]
    for enc_param in re.findall(r"(?:uddg=|RU=|url=)([^&\"'\s>]+)", page_html):
        try:
            decoded_parts.append(urllib.parse.unquote(enc_param))
        except Exception:
            continue
    blob = "\n".join(decoded_parts)
    out: list[tuple[str, str, str]] = []
    seen: set[str] = set()
    for m in _TIKTOK_VIDEO_URL_RE.finditer(blob):
        user_id = m.group(1)
        vid_id = m.group(2)
        if vid_id in seen:
            continue
        seen.add(vid_id)
        out.append((f"https://www.tiktok.com/@{user_id}/video/{vid_id}", user_id, vid_id))
    return out


def _scrape_tiktok_rehydration_items(page_url: str, max_items: int = 24) -> list[dict]:
    try:
        page_html = _fetch_html_text(page_url, timeout=9)
    except Exception:
        return []
    if not page_html:
        return []
    m = _TT_REHYDRATION_RE.search(page_html)
    if not m:
        return []
    try:
        root = json.loads(m.group(1))
    except Exception:
        return []

    items: list[dict] = []
    seen: set[str] = set()
    stack = [root]
    while stack and len(items) < max_items:
        node = stack.pop()
        if isinstance(node, dict):
            vid_id = str(node.get("id") or "").strip()
            author = node.get("author")
            video = node.get("video")
            stats = node.get("stats") if isinstance(node.get("stats"), dict) else {}
            if (
                vid_id.isdigit()
                and 12 <= len(vid_id) <= 25
                and isinstance(author, dict)
                and isinstance(video, dict)
                and vid_id not in seen
            ):
                unique_id = str(author.get("uniqueId") or author.get("unique_id") or "").strip().lstrip("@")
                if unique_id:
                    seen.add(vid_id)
                    cover = str(
                        video.get("cover")
                        or video.get("originCover")
                        or video.get("dynamicCover")
                        or ""
                    ).strip()
                    avatar = str(
                        author.get("avatarMedium")
                        or author.get("avatarLarger")
                        or author.get("avatarThumb")
                        or ""
                    ).strip()
                    desc = str(node.get("desc") or "").strip() or f"Video de @{unique_id}"
                    v_url = f"https://www.tiktok.com/@{unique_id}/video/{vid_id}"
                    item = _make_item(
                        item_id=f"tt_{vid_id}",
                        title=desc,
                        artist=f"@{unique_id}",
                        url=v_url,
                        thumbnail=cover,
                        platform="tiktok",
                        platform_name="TikTok",
                        platform_color="#FE2C55",
                        kind="video",
                        duration=video.get("duration") or 0,
                        views=stats.get("playCount") or stats.get("diggCount") or 0,
                        stream_direct="",
                        download_query=v_url,
                    )
                    item["channel_id"] = unique_id
                    item["channel_url"] = f"https://www.tiktok.com/@{unique_id}"
                    if avatar:
                        item["channel_avatar"] = avatar
                    items.append(item)
                    continue
            for v in node.values():
                if isinstance(v, (dict, list)):
                    stack.append(v)
        elif isinstance(node, list):
            for el in node:
                if isinstance(el, (dict, list)):
                    stack.append(el)
    return items


def _collect_tiktok_search_urls(query: str, max_urls: int = 36) -> list[tuple[str, str, str]]:
    q = str(query or "").strip()
    is_trend = (not q) or (q.lower() in ("tendencias", "trending", "para ti", "fyp", "viral"))
    if is_trend:
        exprs = [
            "site:tiktok.com viral español",
            "site:tiktok.com musica humor",
        ]
    elif q.startswith("@") and " " not in q:
        exprs = [f"site:tiktok.com/{q}"]
    else:
        exprs = [f"site:tiktok.com {q}"]

    # Gentle sequential probing to avoid DuckDuckGo anti-bot burst limits
    found: list[tuple[str, str, str]] = []
    seen_ids: set[str] = set()

    def _add_batch(batch: list[tuple[str, str, str]]):
        for entry in batch:
            vid_id = entry[2]
            if vid_id not in seen_ids:
                seen_ids.add(vid_id)
                found.append(entry)
                if len(found) >= max_urls:
                    return True
        return False

    for expr in exprs:
        enc = urllib.parse.quote_plus(expr)
        candidates = (
            f"https://html.duckduckgo.com/html/?q={enc}",
            f"https://www.bing.com/search?q={enc}&count=20",
            f"https://lite.duckduckgo.com/lite/?q={enc}",
            f"https://search.yahoo.com/search?p={enc}",
        )
        for u in candidates:
            if _SHUTTING_DOWN:
                return found
            try:
                page_html = _fetch_html_text(u, timeout=8)
                batch = _extract_tiktok_links_from_html(page_html)
                if batch and _add_batch(batch):
                    return found
            except Exception:
                continue
            if len(found) >= 16:
                break
        if len(found) >= max_urls:
            break

    # Typo rescue: collapse repeated trailing chars (e.g. "panillaa" -> "panilla")
    if not found and not is_trend:
        cleaned = re.sub(r"([a-záéíóúñ])\1+$", r"\1", q, flags=re.IGNORECASE).strip()
        if cleaned and cleaned.lower() != q.lower():
            enc2 = urllib.parse.quote_plus(f"site:tiktok.com {cleaned}")
            for u in (
                f"https://html.duckduckgo.com/html/?q={enc2}",
                f"https://www.bing.com/search?q={enc2}&count=20",
            ):
                if _SHUTTING_DOWN:
                    break
                try:
                    page_html = _fetch_html_text(u, timeout=8)
                    batch = _extract_tiktok_links_from_html(page_html)
                    if batch and _add_batch(batch):
                        return found
                except Exception:
                    continue
                if found:
                    break
    return found


def _search_tiktok_user_ytdlp(handle: str, limit: int, offset: int = 0) -> tuple[list[dict], bool]:
    if not ensure_ytdlp_installed():
        return [], False
    import yt_dlp

    clean_handle = handle.strip().lstrip("@")
    if not clean_handle:
        return [], False
    safe_limit = 30 if int(limit or 0) <= 0 else max(1, min(40, int(limit)))
    safe_offset = max(0, int(offset))
    ydl_opts = _base_ytdlp_opts(timeout=12)
    ydl_opts["extract_flat"] = "in_playlist"
    ydl_opts["playliststart"] = safe_offset + 1
    ydl_opts["playlistend"] = safe_offset + safe_limit + 1
    ydl_opts.pop("cookiefile", None)
    ydl_opts.pop("cookiesfrombrowser", None)
    ydl_opts.pop("extractor_args", None)
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(f"https://www.tiktok.com/@{clean_handle}", download=False)
    if not isinstance(info, dict):
        return [], False
    entries = list(info.get("entries") or [])
    has_more = len(entries) > safe_limit
    results: list[dict] = []
    for e in entries[:safe_limit]:
        if not isinstance(e, dict):
            continue
        vid_id = str(e.get("id") or "").strip()
        page_url = str(e.get("webpage_url") or e.get("url") or "").strip()
        if not page_url and vid_id:
            page_url = f"https://www.tiktok.com/@{clean_handle}/video/{vid_id}"
        if not page_url:
            continue
        title = str(e.get("title") or e.get("description") or f"Video de @{clean_handle}").strip()
        item = _make_item(
            item_id=f"tt_{vid_id or hashlib.sha1(page_url.encode('utf-8')).hexdigest()[:12]}",
            title=title,
            artist=f"@{clean_handle}",
            url=page_url,
            thumbnail=_pick_best_thumbnail(e),
            platform="tiktok",
            platform_name="TikTok",
            platform_color="#FE2C55",
            kind="video",
            duration=e.get("duration") or 0,
            views=e.get("view_count") or e.get("like_count") or 0,
            download_query=page_url,
        )
        item["channel_id"] = clean_handle
        item["channel_url"] = f"https://www.tiktok.com/@{clean_handle}"
        results.append(item)
    return results, has_more


def _search_tiktok_web_oembed(
    query: str,
    limit: int = 24,
    offset: int = 0,
) -> tuple[list[dict], bool]:
    q_clean = str(query or "").strip()
    q_key = q_clean.lower() or "tendencias"
    safe_limit = max(1, min(30, int(limit or 24)))
    safe_offset = max(0, int(offset))
    now = time.monotonic()

    is_trend = (not q_clean) or (q_key in ("tendencias", "trending", "para ti", "fyp", "viral"))
    if safe_offset == 0:
        # 1) Try TikTok's own public hydration JSON for Explore ("Para Ti") or Tag feeds
        if is_trend:
            direct_items = _scrape_tiktok_rehydration_items("https://www.tiktok.com/explore", max_items=safe_limit)
            if direct_items:
                return direct_items, False
        else:
            tag_slug = re.sub(r"[^a-zA-Z0-9áéíóúñÁÉÍÓÚÑ]+", "", q_clean).lower()
            if tag_slug:
                tag_items = _scrape_tiktok_rehydration_items(
                    f"https://www.tiktok.com/tag/{urllib.parse.quote(tag_slug)}",
                    max_items=safe_limit,
                )
                if len(tag_items) >= 4:
                    return tag_items, False

    found: list[tuple[str, str, str]] = []
    dominant_handle = ""

    with _TT_URLS_CACHE_LOCK:
        cached = _TT_URLS_CACHE.get(q_key)
        if cached is not None:
            ts, saved_urls, saved_handle = cached
            if (now - ts) <= 600.0:
                _TT_URLS_CACHE.move_to_end(q_key)
                found = list(saved_urls)
                dominant_handle = saved_handle
            else:
                _TT_URLS_CACHE.pop(q_key, None)

    if not found:
        found = _collect_tiktok_search_urls(q_clean, max_urls=36)
        if found:
            counts: dict[str, int] = {}
            for _u, usr, _vid in found:
                ul = usr.lower()
                counts[ul] = counts.get(ul, 0) + 1
            if counts:
                top_user, top_hits = max(counts.items(), key=lambda kv: kv[1])
                if top_hits >= 2 and (top_hits / max(1.0, float(len(found)))) >= 0.30:
                    dominant_handle = top_user
            with _TT_URLS_CACHE_LOCK:
                _TT_URLS_CACHE[q_key] = (now, list(found), dominant_handle)
                _TT_URLS_CACHE.move_to_end(q_key)
                while len(_TT_URLS_CACHE) > 25:
                    _TT_URLS_CACHE.popitem(last=False)

    if dominant_handle and not is_trend:
        try:
            u_items, u_more = _search_tiktok_user_ytdlp(dominant_handle, max(24, safe_limit), offset=safe_offset)
            if u_items:
                return u_items, (u_more or len(found) > safe_offset + safe_limit)
        except Exception:
            pass

    page_urls = found[safe_offset : safe_offset + safe_limit]
    if not page_urls:
        return [], False
    has_more = len(found) > (safe_offset + safe_limit)

    items: list[dict] = []
    pool = ThreadPoolExecutor(max_workers=min(4, len(page_urls)))
    try:
        futs = [pool.submit(_fetch_tiktok_oembed_item, u, usr, vid) for (u, usr, vid) in page_urls]
        for fut in futs:
            if _SHUTTING_DOWN:
                break
            try:
                it = fut.result(timeout=14)
                if it:
                    items.append(it)
            except Exception:
                continue
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    return items, has_more


def _search_tiktok(query: str, limit: int, offset: int = 0) -> tuple[list[dict], bool]:
    q = str(query or "").strip()
    safe_limit = 30 if int(limit or 0) <= 0 else max(1, min(40, int(limit)))
    safe_offset = max(0, int(offset))
    is_user = q.startswith("@") and " " not in q and len(q) >= 2
    is_trend = (not q) or (q.lower() in ("tendencias", "trending", "para ti", "fyp", "viral"))

    if is_user:
        try:
            u_items, u_more = _search_tiktok_user_ytdlp(q, safe_limit, offset=safe_offset)
            if u_items:
                return u_items, u_more
        except Exception:
            pass
        try:
            pw_u_items, pw_u_more = _pw_fetch_tiktok_items("user", q, limit=safe_limit, offset=safe_offset)
            if pw_u_items:
                return pw_u_items, pw_u_more
        except Exception:
            pass
    elif is_trend:
        try:
            pw_items, pw_more = _pw_fetch_tiktok_items("foryou", "", limit=safe_limit, offset=safe_offset)
            if pw_items:
                return pw_items, pw_more
        except Exception:
            pass
    else:
        try:
            pw_s_items, pw_s_more = _pw_fetch_tiktok_items("search", q, limit=safe_limit, offset=safe_offset)
            if pw_s_items:
                return pw_s_items, pw_s_more
        except Exception:
            pass

    if is_user:
        handle = urllib.parse.quote(q.lstrip("@"))
        api_url = f"https://www.tikwm.com/api/user/posts?unique_id={handle}&count={safe_limit}&cursor={safe_offset}"
    elif is_trend:
        api_url = f"https://www.tikwm.com/api/feed/list?region=EC&count={safe_limit}"
    else:
        enc_q = urllib.parse.quote_plus(q)
        api_url = f"https://www.tikwm.com/api/feed/search?keywords={enc_q}&count={safe_limit}&cursor={safe_offset}&hd=1"

    data = None
    try:
        data = _tikwm_get_json(api_url, timeout=8)
    except Exception:
        data = None

    if isinstance(data, dict) and int(data.get("code", -1)) == 0:
        payload_data = data.get("data")
        has_more = False
        if isinstance(payload_data, list):
            raw_videos = payload_data
        elif isinstance(payload_data, dict):
            raw_videos = list(payload_data.get("videos") or [])
            has_more = bool(payload_data.get("hasMore"))
        else:
            raw_videos = []
        results: list[dict] = []
        for row in raw_videos:
            item = _tikwm_row_to_item(row)
            if item:
                results.append(item)
        if results:
            return results, has_more

    try:
        w_items, w_more = _search_tiktok_web_oembed(q, limit=min(24, safe_limit), offset=safe_offset)
        if w_items:
            return w_items, w_more
    except Exception:
        pass

    raise RuntimeError(
        f"No se encontraron videos de TikTok para «{q or 'tendencias'}». "
        "Revisa la ortografía, prueba con @usuario o pega el enlace directo de un video."
    )


def _extract_tiktok_url(clean_url: str, limit: int = 30, offset: int = 0) -> dict:
    if _is_tiktok_user_url(clean_url):
        handle = urllib.parse.urlparse(clean_url).path.strip("/").split("/")[0]
        items, has_more = _search_tiktok(handle, limit=limit, offset=offset)
        return {
            "schema": JSON_SCHEMA_VERSION,
            "query": clean_url,
            "platform": "tiktok",
            "platform_name": "TikTok",
            "generated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
            "count": len(items),
            "offset": offset,
            "next_offset": offset + len(items),
            "has_more": has_more,
            "matched_channel": {
                "id": handle.lstrip("@"),
                "name": handle,
                "url": f"https://www.tiktok.com/{handle}",
            },
            "from_cache": False,
            "items": items,
        }

    enc_u = urllib.parse.quote(clean_url, safe="")
    try:
        data = _tikwm_get_json(f"https://www.tikwm.com/api/?url={enc_u}&hd=1", timeout=12)
        if isinstance(data, dict) and int(data.get("code", -1)) == 0 and isinstance(data.get("data"), dict):
            row = data["data"]
            if row.get("images") and not (row.get("play") or row.get("hdplay")):
                raise RuntimeError("Este enlace es una publicación de fotos (carrusel) de TikTok, no un video.")
            item = _tikwm_row_to_item(row)
            if item:
                return {
                    "schema": JSON_SCHEMA_VERSION,
                    "query": clean_url,
                    "platform": "tiktok",
                    "platform_name": "TikTok",
                    "generated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
                    "count": 1,
                    "offset": 0,
                    "next_offset": 1,
                    "has_more": False,
                    "matched_channel": (
                        {"id": item.get("channel_id", ""), "name": item.get("artist", ""), "url": item["channel_url"]}
                        if item.get("channel_url")
                        else None
                    ),
                    "from_cache": False,
                    "items": [item],
                }
    except RuntimeError:
        raise
    except Exception:
        pass

    if not ensure_ytdlp_installed():
        raise RuntimeError("No se pudo obtener el video de TikTok.")
    import yt_dlp

    ydl_opts = _base_ytdlp_opts(timeout=12)
    ydl_opts["noplaylist"] = True
    ydl_opts.pop("cookiefile", None)
    ydl_opts.pop("cookiesfrombrowser", None)
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(clean_url, download=False)
    if not isinstance(info, dict):
        raise RuntimeError("No se obtuvieron datos de este enlace de TikTok.")
    creator = str(info.get("uploader") or info.get("creator") or "TikTok").strip()
    item = _make_item(
        item_id=f"tt_{info.get('id') or ''}",
        title=str(info.get("title") or clean_url),
        artist=f"@{creator.lstrip('@')}" if creator else "TikTok",
        url=str(info.get("webpage_url") or clean_url),
        thumbnail=_pick_best_thumbnail(info),
        platform="tiktok",
        platform_name="TikTok",
        platform_color="#FE2C55",
        kind="video",
        duration=info.get("duration") or 0,
        views=info.get("view_count") or 0,
        stream_direct=str(info.get("url") or "").strip(),
    )
    return {
        "schema": JSON_SCHEMA_VERSION,
        "query": clean_url,
        "platform": "tiktok",
        "platform_name": "TikTok",
        "generated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
        "count": 1,
        "offset": 0,
        "next_offset": 1,
        "has_more": False,
        "from_cache": False,
        "items": [item],
    }


def normalize_external_item(raw: dict, source: dict | None = None) -> dict | None:
    if not isinstance(raw, dict):
        return None
    title = str(raw.get("title") or raw.get("name") or raw.get("trackName") or "").strip()
    url = str(raw.get("url") or raw.get("link") or raw.get("webpage_url") or raw.get("href") or "").strip()
    if not title and not url:
        return None
    artist = raw.get("artist") or raw.get("channel") or raw.get("uploader") or raw.get("author") or ""
    if isinstance(artist, dict):
        artist = artist.get("name") or ""
    album = raw.get("album") or ""
    if isinstance(album, dict):
        album = album.get("title") or ""
    thumb = raw.get("thumbnail") or raw.get("image") or raw.get("cover") or raw.get("artwork") or ""
    if isinstance(thumb, dict):
        thumb = thumb.get("url") or thumb.get("medium") or ""
    src_id = (source or {}).get("id") or str(raw.get("platform") or "custom")
    src_name = (source or {}).get("full_name") or str(raw.get("platform_name") or src_id)
    src_color = (source or {}).get("color") or str(raw.get("platform_color") or "#0B57D0")
    kind = str(raw.get("kind") or raw.get("type") or "").lower()
    if kind not in ("music", "video"):
        kind = "music" if (source or {}).get("category") == "Música" else "video"
    return _make_item(
        item_id=str(raw.get("id") or ""),
        title=title or url,
        artist=str(artist),
        album=str(album),
        url=url,
        thumbnail=str(thumb),
        platform=src_id,
        platform_name=src_name,
        platform_color=src_color,
        kind=kind,
        duration=raw.get("duration") or 0,
        views=raw.get("views") or raw.get("view_count") or 0,
        stream_direct=str(raw.get("stream_direct") or raw.get("preview") or ""),
        download_query=str(raw.get("download_query") or ""),
    )


def parse_json_payload(data, source: dict | None = None, query: str = "") -> dict:
    raw_items = []
    if isinstance(data, list):
        raw_items = data
    elif isinstance(data, dict):
        for key in ("items", "results", "data", "tracks", "videos", "entries"):
            if isinstance(data.get(key), list):
                raw_items = data[key]
                break
        if not raw_items and (data.get("title") or data.get("url")):
            raw_items = [data]

    items = []
    for raw in raw_items:
        norm = normalize_external_item(raw, source=source)
        if norm:
            items.append(norm)

    src_id = (source or {}).get("id") or (data.get("platform") if isinstance(data, dict) else "imported") or "imported"
    src_name = (source or {}).get("full_name") or (data.get("platform_name") if isinstance(data, dict) else "JSON Importado") or "JSON Importado"
    return {
        "schema": JSON_SCHEMA_VERSION,
        "query": query or (data.get("query", "") if isinstance(data, dict) else ""),
        "platform": src_id,
        "platform_name": src_name,
        "generated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
        "count": len(items),
        "from_cache": False,
        "items": items,
    }


def _search_custom_json(query: str, source: dict, limit: int) -> list[dict]:
    endpoint = str(source.get("endpoint") or "").strip()
    if not endpoint:
        return []
    encoded = urllib.parse.quote_plus(query)
    if endpoint.startswith(("http://", "https://")):
        url = endpoint.replace("{q}", encoded).replace("{limit}", str(limit))
        data = _http_get_json(url, timeout=15)
        parsed = parse_json_payload(data, source=source, query=query)
        return parsed["items"][:limit]
    local_path = Path(endpoint)
    if local_path.is_file():
        data = json.loads(local_path.read_text(encoding="utf-8"))
        parsed = parse_json_payload(data, source=source, query=query)
        ql = query.lower().strip()
        if not ql:
            return parsed["items"][:limit]
        return [
            it for it in parsed["items"]
            if ql in it["title"].lower() or ql in it["artist"].lower() or ql in it["album"].lower()
        ][:limit]
    return []


def get_channel_videos(
    channel_url: str,
    limit: int = 40,
    offset: int = 0,
    is_music: bool = False,
) -> dict:
    clean_url = str(channel_url or "").strip()
    safe_limit = 40 if int(limit or 0) <= 0 else max(1, int(limit))
    safe_offset = max(0, int(offset))
    if _is_tiktok_url(clean_url):
        return _extract_tiktok_url(clean_url, limit=safe_limit, offset=safe_offset)
    items, has_more, ch_meta = _fetch_yt_tab_entries(
        clean_url,
        limit=safe_limit,
        offset=safe_offset,
        is_music=is_music,
    )
    platform = "yt_music" if is_music else "youtube"
    pname = "YT Music" if is_music else "YouTube"
    return {
        "schema": JSON_SCHEMA_VERSION,
        "query": clean_url,
        "platform": platform,
        "platform_name": pname,
        "generated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
        "count": len(items),
        "offset": safe_offset,
        "next_offset": safe_offset + len(items),
        "has_more": has_more,
        "matched_channel": ch_meta,
        "from_cache": False,
        "items": items,
    }


def get_related_videos(
    item: dict,
    limit: int = 24,
    offset: int = 0,
    exclude_ids: list[str] | set[str] | None = None,
) -> dict:
    if not isinstance(item, dict):
        return {
            "schema": JSON_SCHEMA_VERSION,
            "query": "",
            "platform": "youtube",
            "platform_name": "Relacionados",
            "generated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
            "count": 0,
            "offset": 0,
            "next_offset": 0,
            "has_more": False,
            "from_cache": False,
            "items": [],
        }

    safe_limit = max(6, int(limit))
    safe_offset = max(0, int(offset))
    current_id = str(item.get("id") or "").strip()
    title = str(item.get("title") or "").strip()
    artist = str(item.get("artist") or "").strip()
    platform = str(item.get("platform") or "youtube").lower()
    channel_url = str(item.get("channel_url") or "").strip()
    is_music = item.get("kind") == "music" or platform in ("yt_music", "deezer", "itunes", "soundcloud")

    related_items: list[dict] = []
    seen_keys: set[str] = set()
    if current_id:
        seen_keys.add(current_id.lower())
    for ex in (exclude_ids or ()):
        exs = str(ex or "").strip().lower()
        if exs:
            seen_keys.add(exs)

    def _append_unique(batch: list[dict]):
        for cand in batch:
            cid = str(cand.get("id") or "").strip().lower()
            curl = str(cand.get("url") or "").strip().lower()
            key = cid or curl
            if not key or key in seen_keys:
                continue
            seen_keys.add(key)
            related_items.append(cand)
            if len(related_items) >= safe_limit:
                break

    has_more = False
    if platform in ("youtube", "yt_music"):
        is_ytm = platform == "yt_music"
        native_items: list[dict] = []
        if current_id and safe_offset == 0:
            if is_ytm:
                native_items = _fetch_ytm_next_native(current_id, limit=safe_limit + 6)
            else:
                native_items = _fetch_yt_watch_related_native(current_id, limit=safe_limit + 6)
        if len(native_items) >= min(10, safe_limit):
            _append_unique(native_items)
            has_more = True
        else:
            half = max(6, safe_limit // 2)
            search_q = artist if (is_ytm and artist) else (f"{artist} {title}".strip() if artist else title)
            broad_q = title if (artist and safe_offset > 0) else artist
            tasks = [
                ("search", lambda: _search_yt_music_native(search_q, safe_limit + 4, offset=safe_offset) if is_ytm else _search_yt_family_detailed(search_q, safe_limit + 4, is_music=False, offset=safe_offset)),
            ]
            if channel_url:
                ch_off = safe_offset // 2
                tasks.append(
                    (
                        "channel",
                        lambda: _fetch_yt_tab_entries(
                            channel_url,
                            limit=half + 4,
                            offset=ch_off,
                            is_music=is_ytm,
                        ),
                    )
                )
            if broad_q and safe_offset > 0:
                tasks.append(
                    (
                        "broad",
                        lambda: _search_yt_family_detailed(broad_q, half + 4, is_music=is_ytm, offset=max(0, safe_offset - half)),
                    )
                )
            buckets: dict[str, list[dict]] = {}
            pool = ThreadPoolExecutor(max_workers=len(tasks))
            try:
                fut_map = {pool.submit(fn): label for label, fn in tasks}
                for fut in fut_map:
                    if _SHUTTING_DOWN:
                        break
                    label = fut_map[fut]
                    try:
                        res = fut.result(timeout=16)
                        b_items, b_more = res[0], bool(res[1])
                        buckets[label] = b_items or []
                        if b_more:
                            has_more = True
                    except Exception:
                        buckets[label] = []
            finally:
                pool.shutdown(wait=False, cancel_futures=True)
            ch_list = buckets.get("channel") or []
            sr_list = buckets.get("search") or []
            br_list = buckets.get("broad") or []
            max_len = max(len(native_items), len(ch_list), len(sr_list), len(br_list), 0)
            interleaved: list[dict] = []
            for idx in range(max_len):
                if idx < len(native_items):
                    interleaved.append(native_items[idx])
                if idx < len(sr_list):
                    interleaved.append(sr_list[idx])
                if idx < len(ch_list):
                    interleaved.append(ch_list[idx])
                if idx < len(br_list):
                    interleaved.append(br_list[idx])
            _append_unique(interleaved)
    elif platform == "deezer":
        q = artist or title
        if q:
            raw = _search_deezer(q, safe_limit + 4, offset=safe_offset)
            has_more = len(raw) > safe_limit
            _append_unique(raw)
    elif platform == "itunes":
        q = artist or title
        if q:
            raw = _search_itunes(q, safe_limit + 4, offset=safe_offset)
            has_more = len(raw) > safe_limit
            _append_unique(raw)
    elif platform == "soundcloud":
        q = f"{artist} {title}".strip() if artist else title
        if q:
            raw = _search_soundcloud(q, safe_limit + 4, offset=safe_offset)
            has_more = len(raw) > safe_limit
            _append_unique(raw)
    elif platform == "dailymotion":
        q = artist or title
        if q:
            raw, has_more = _search_dailymotion(q, safe_limit + 4, offset=safe_offset)
            _append_unique(raw)
    elif platform == "radio":
        q = title.split(" ")[0] if title else "music"
        raw, has_more = _search_radio(q, safe_limit + 4, offset=safe_offset)
        _append_unique(raw)
    elif platform == "audius":
        q = artist or title
        if q:
            raw, has_more = _search_audius(q, safe_limit + 4, offset=safe_offset)
            _append_unique(raw)
    elif platform == "mixcloud":
        q = artist or title
        if q:
            raw, has_more = _search_mixcloud(q, safe_limit + 4, offset=safe_offset)
            _append_unique(raw)
    elif platform == "archive":
        q = artist or title
        if q:
            raw, has_more = _search_archive(q, safe_limit + 4, offset=safe_offset)
            _append_unique(raw)
    elif platform == "peertube":
        q = artist or title
        if q:
            raw, has_more = _search_peertube(q, safe_limit + 4, offset=safe_offset)
            _append_unique(raw)
    elif platform == "podcasts":
        q = artist or title
        if q:
            raw, has_more = _search_podcasts(q, safe_limit + 4, offset=safe_offset)
            _append_unique(raw)
    elif platform == "tiktok":
        q = artist if (artist and safe_offset == 0) else (" ".join(title.split()[:4]) or artist or "tendencias")
        raw, has_more = _search_tiktok(q, min(30, safe_limit + 4), offset=safe_offset)
        _append_unique(raw)
    elif is_music:
        q = f"{artist} {title}".strip() if artist else title
        if q:
            raw, r_more, _ = _search_yt_family_detailed(q, safe_limit + 4, is_music=True, offset=safe_offset)
            has_more = r_more
            _append_unique(raw)
    else:
        q = f"{artist} {title}".strip() if artist else title
        if q:
            raw, r_more, _ = _search_yt_family_detailed(q, safe_limit + 4, is_music=False, offset=safe_offset)
            has_more = r_more
            _append_unique(raw)

    related_items = _rank_items_youtube_style(
        related_items,
        query=artist or title,
        is_music=is_music,
        is_related=True,
    )
    _attach_cached_channel_avatars(related_items)
    if not related_items:
        has_more = False

    return {
        "schema": JSON_SCHEMA_VERSION,
        "query": title or artist,
        "platform": platform,
        "platform_name": "Relacionados",
        "generated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
        "count": len(related_items),
        "offset": safe_offset,
        "next_offset": safe_offset + safe_limit,
        "has_more": has_more,
        "from_cache": False,
        "items": related_items,
    }


def extract_single_url(url: str, limit: int = 40, offset: int = 0) -> dict:
    clean_url = url.strip()
    if _is_tiktok_url(clean_url):
        return _extract_tiktok_url(clean_url, limit=limit, offset=offset)
    is_music = "music.youtube.com" in clean_url.lower()
    if _is_youtube_channel_url(clean_url) or _is_youtube_playlist_url(clean_url):
        return get_channel_videos(clean_url, limit=limit, offset=offset, is_music=is_music)

    if not ensure_ytdlp_installed():
        raise RuntimeError("No se pudo instalar yt-dlp para leer el enlace.")
    import yt_dlp

    ydl_opts = _base_ytdlp_opts(timeout=12)
    ydl_opts["noplaylist"] = True
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(clean_url, download=False)
    if not isinstance(info, dict):
        raise RuntimeError("No se obtuvieron metadatos de la URL.")

    extractor = str(info.get("extractor_key") or "Link").lower()
    if "music" in clean_url.lower() and "youtube" in clean_url.lower():
        platform, pname, color, kind = "yt_music", "YT Music", "#FF0033", "music"
    elif "youtube" in extractor or "youtu" in clean_url.lower():
        platform, pname, color, kind = "youtube", "YouTube", "#FF0000", "video"
    elif "soundcloud" in extractor:
        platform, pname, color, kind = "soundcloud", "SoundCloud", "#FF5500", "music"
    else:
        platform, pname, color, kind = extractor, str(info.get("extractor_key") or "Enlace"), "#0B57D0", "video"

    channel_url = _normalize_channel_base_url(str(info.get("channel_url") or info.get("uploader_url") or "").strip())
    channel_id = str(info.get("channel_id") or info.get("uploader_id") or "").strip()
    channel_name = str(info.get("channel") or info.get("uploader") or "").strip()

    item = _make_item(
        item_id=str(info.get("id") or ""),
        title=str(info.get("title") or clean_url),
        artist=channel_name,
        url=str(info.get("webpage_url") or clean_url),
        thumbnail=_pick_best_thumbnail(info),
        platform=platform,
        platform_name=pname,
        platform_color=color,
        kind=kind,
        duration=info.get("duration"),
        views=info.get("view_count"),
    )
    if channel_id:
        item["channel_id"] = channel_id
    if channel_url:
        item["channel_url"] = channel_url

    matched_channel: dict | None = None
    if channel_url:
        prof = get_channel_profile(channel_url) if "youtube.com" in channel_url.lower() else None
        matched_channel = dict(prof) if prof else {"name": channel_name, "url": channel_url, "id": channel_id}
        if not matched_channel.get("name"):
            matched_channel["name"] = channel_name
        if matched_channel.get("avatar"):
            item["channel_avatar"] = matched_channel["avatar"]
        if matched_channel.get("subscribers_text"):
            item["channel_subscribers_text"] = matched_channel["subscribers_text"]
    return {
        "schema": JSON_SCHEMA_VERSION,
        "query": clean_url,
        "platform": platform,
        "platform_name": pname,
        "generated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
        "count": 1,
        "offset": 0,
        "next_offset": 1,
        "has_more": False,
        "matched_channel": matched_channel,
        "from_cache": False,
        "items": [item],
    }


_YT_SEARCH_SP = {
    "all": "",
    "videos": "EgIQAQ%3D%3D",
    "playlists": "EgIQAw%3D%3D",
    "live": "EgJAAQ%3D%3D",
}


def _yt_read_text(obj) -> str:
    if isinstance(obj, str):
        return obj.strip()
    if not isinstance(obj, dict):
        return ""
    if isinstance(obj.get("simpleText"), str):
        return obj["simpleText"].strip()
    if isinstance(obj.get("content"), str):
        return obj["content"].strip()
    runs = obj.get("runs")
    if isinstance(runs, list):
        return "".join(str(r.get("text") or "") for r in runs if isinstance(r, dict)).strip()
    return ""


def _yt_parse_duration_text(text: str) -> int:
    clean = (text or "").strip()
    if not clean or ":" not in clean:
        return 0
    parts = clean.split(":")
    if not (2 <= len(parts) <= 3):
        return 0
    try:
        nums = [int(p) for p in parts]
    except ValueError:
        return 0
    if len(nums) == 2:
        return nums[0] * 60 + nums[1]
    return nums[0] * 3600 + nums[1] * 60 + nums[2]


def _yt_parse_count_text(text: str) -> int:
    clean = (text or "").strip().lower().replace("\xa0", " ")
    if not clean:
        return 0
    m = re.search(r"([0-9]+(?:[.,][0-9]+)?)\s*(b|m|mill|k|mil)?", clean)
    if not m:
        return 0
    num_raw = m.group(1)
    suffix = m.group(2) or ""
    if suffix:
        try:
            val = float(num_raw.replace(",", "."))
        except ValueError:
            return 0
        mult = 1
        if suffix in ("m", "mill"):
            mult = 1_000_000
        elif suffix in ("k", "mil"):
            mult = 1_000
        elif suffix == "b":
            mult = 1_000_000_000
        return int(val * mult)
    digits = re.sub(r"[^0-9]", "", clean)
    try:
        return int(digits) if digits else 0
    except ValueError:
        return 0


def _yt_extract_nav_channel(obj: dict | None) -> tuple[str, str, str]:
    if not isinstance(obj, dict):
        return "", "", ""
    name = _yt_read_text(obj)
    runs = obj.get("runs")
    nav = obj.get("navigationEndpoint")
    if not isinstance(nav, dict) and isinstance(runs, list) and runs and isinstance(runs[0], dict):
        nav = runs[0].get("navigationEndpoint")
    browse = nav.get("browseEndpoint") if isinstance(nav, dict) else None
    if not isinstance(browse, dict):
        return name, "", ""
    ch_id = str(browse.get("browseId") or "").strip()
    canon = str(browse.get("canonicalBaseUrl") or "").strip()
    if canon.startswith("/"):
        ch_url = f"https://www.youtube.com{canon}"
    elif ch_id.startswith("UC"):
        ch_url = f"https://www.youtube.com/channel/{ch_id}"
    else:
        ch_url = ""
    return name, _normalize_channel_base_url(ch_url), ch_id


def _yt_pick_thumb_sources(node, fallback: str = "") -> str:
    best_url = ""
    best_w = -1
    stack = [node]
    while stack:
        cur = stack.pop()
        if isinstance(cur, dict):
            for key in ("thumbnails", "sources"):
                arr = cur.get(key)
                if isinstance(arr, list):
                    for t in arr:
                        if not isinstance(t, dict):
                            continue
                        u = str(t.get("url") or "").strip()
                        if not u.startswith(("http://", "https://")):
                            continue
                        try:
                            w = int(t.get("width") or 0)
                        except (TypeError, ValueError):
                            w = 0
                        if w >= best_w:
                            best_w = w
                            best_url = u
            for v in cur.values():
                if isinstance(v, (dict, list)):
                    stack.append(v)
        elif isinstance(cur, list):
            stack.extend(cur)
    return best_url or fallback


def _yt_http_get_html(url: str, timeout: int = 9) -> str:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": HTTP_UA,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "es-419,es;q=0.9,en;q=0.8",
            "Accept-Encoding": "gzip",
            "Cookie": "CONSENT=YES+cb.20230531-04-p0.es+FX+908",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout, context=get_ssl_context()) as resp:
        raw_bytes = resp.read(5_000_000)
        enc = str(resp.headers.get("Content-Encoding") or "").lower()
    if "gzip" in enc:
        raw_bytes = gzip.decompress(raw_bytes)
    return raw_bytes.decode("utf-8", errors="replace")


def _yt_extract_initial_data(page_html: str) -> tuple[dict | None, str]:
    if not page_html:
        return None, ""
    api_key = ""
    m_key = re.search(r'"INNERTUBE_API_KEY"\s*:\s*"([^"]+)"', page_html)
    if m_key:
        api_key = m_key.group(1).strip()

    decoder = json.JSONDecoder()
    for marker in ("var ytInitialData = ", 'window["ytInitialData"] = ', "ytInitialData = "):
        pos = page_html.find(marker)
        if pos < 0:
            continue
        start = page_html.find("{", pos + len(marker))
        if start < 0:
            continue
        try:
            obj, _ = decoder.raw_decode(page_html, start)
            if isinstance(obj, dict):
                return obj, api_key
        except Exception:
            continue
    return None, api_key


def _yt_fetch_continuation(api_key: str, token: str, timeout: int = 9) -> dict | None:
    if not api_key or not token:
        return None
    body = json.dumps(
        {
            "context": {
                "client": {
                    "clientName": "WEB",
                    "clientVersion": "2.20251201.00.00",
                    "hl": "es-419",
                }
            },
            "continuation": token,
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        f"https://www.youtube.com/youtubei/v1/search?key={urllib.parse.quote(api_key)}",
        data=body,
        headers={
            "User-Agent": HTTP_UA,
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Accept-Encoding": "gzip",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout, context=get_ssl_context()) as resp:
        raw_bytes = resp.read(5_000_000)
        enc = str(resp.headers.get("Content-Encoding") or "").lower()
    if "gzip" in enc:
        raw_bytes = gzip.decompress(raw_bytes)
    data = json.loads(raw_bytes.decode("utf-8", errors="replace"))
    return data if isinstance(data, dict) else None


def _yt_renderer_to_item(wrapper: dict, is_music: bool = False) -> tuple[dict | None, dict | None]:
    if not isinstance(wrapper, dict):
        return None, None

    if "videoRenderer" in wrapper and isinstance(wrapper["videoRenderer"], dict):
        vr = wrapper["videoRenderer"]
        vid_id = str(vr.get("videoId") or "").strip()
        title = _yt_read_text(vr.get("title"))
        if not vid_id or not title:
            return None, None

        length_txt = _yt_read_text(vr.get("lengthText"))
        dur_s = _yt_parse_duration_text(length_txt)
        views_txt = _yt_read_text(vr.get("viewCountText")) or _yt_read_text(vr.get("shortViewCountText"))
        views_val = _yt_parse_count_text(views_txt)

        is_live = False
        for badge in vr.get("badges") or []:
            if not isinstance(badge, dict):
                continue
            mbr = badge.get("metadataBadgeRenderer")
            if isinstance(mbr, dict):
                style = str(mbr.get("style") or "").upper()
                lbl = str(mbr.get("label") or "").lower()
                if "LIVE" in style or "en vivo" in lbl or "directo" in lbl or lbl == "live":
                    is_live = True
                    break
        if not is_live:
            for ov in vr.get("thumbnailOverlays") or []:
                if not isinstance(ov, dict):
                    continue
                tsr = ov.get("thumbnailOverlayTimeStatusRenderer")
                if isinstance(tsr, dict) and str(tsr.get("style") or "").upper() == "LIVE":
                    is_live = True
                    break
        if not is_live and not length_txt and ("viendo" in views_txt.lower() or "watching" in views_txt.lower()):
            is_live = True

        owner_obj = vr.get("ownerText") or vr.get("longBylineText") or vr.get("shortBylineText")
        artist, ch_url, ch_id = _yt_extract_nav_channel(owner_obj)

        thumb = _pick_best_thumbnail(vr, f"https://i.ytimg.com/vi/{vid_id}/hq720.jpg")
        url = f"https://music.youtube.com/watch?v={vid_id}" if is_music else f"https://www.youtube.com/watch?v={vid_id}"
        item = _make_item(
            item_id=vid_id,
            title=title,
            artist=artist,
            url=url,
            thumbnail=thumb,
            platform="yt_music" if is_music else "youtube",
            platform_name="YT Music" if is_music else "YouTube",
            platform_color="#FF0033" if is_music else "#FF0000",
            kind="music" if is_music else "video",
            duration=0 if is_live else dur_s,
            views=views_val,
        )
        if is_live:
            item["is_live"] = True
            item["duration_text"] = "EN VIVO"
            if views_txt:
                item["views_text"] = views_txt
        if ch_id:
            item["channel_id"] = ch_id
        if ch_url:
            item["channel_url"] = ch_url
        ch_thumb = _yt_pick_thumb_sources(vr.get("channelThumbnailSupportedRenderers"))
        if ch_thumb:
            item["channel_avatar"] = ch_thumb
        return item, None

    if "playlistRenderer" in wrapper and isinstance(wrapper["playlistRenderer"], dict):
        pr = wrapper["playlistRenderer"]
        pl_id = str(pr.get("playlistId") or "").strip()
        title = _yt_read_text(pr.get("title"))
        if not pl_id or not title or pl_id.startswith(("RD", "LL", "WL")):
            return None, None
        byline = pr.get("longBylineText") or pr.get("shortBylineText")
        artist, ch_url, ch_id = _yt_extract_nav_channel(byline)
        v_count = _yt_parse_count_text(str(pr.get("videoCount") or _yt_read_text(pr.get("videoCountText")) or ""))
        thumb = _yt_pick_thumb_sources(pr.get("thumbnails"))
        pl_url = f"https://www.youtube.com/playlist?list={pl_id}"
        item = _make_item(
            item_id=pl_id,
            title=title,
            artist=artist or "Playlist de YouTube",
            url=pl_url,
            thumbnail=thumb,
            platform="yt_music" if is_music else "youtube",
            platform_name="YT Music" if is_music else "YouTube",
            platform_color="#FF0033" if is_music else "#FF0000",
            kind="music" if is_music else "video",
            duration=0,
            views=0,
        )
        item["is_playlist"] = True
        item["video_count"] = v_count
        item["duration_text"] = f"{v_count} videos" if v_count > 0 else "Playlist"
        item["views_text"] = "Playlist"
        if ch_id:
            item["channel_id"] = ch_id
        if ch_url:
            item["channel_url"] = ch_url
        return item, None

    if "lockupViewModel" in wrapper and isinstance(wrapper["lockupViewModel"], dict):
        lv = wrapper["lockupViewModel"]
        ctype = str(lv.get("contentType") or "").upper()
        pl_id = str(lv.get("contentId") or "").strip()
        if not pl_id or "PLAYLIST" not in ctype or pl_id.startswith(("RD", "LL", "WL")):
            return None, None
        meta_vm = lv.get("metadata", {}).get("lockupMetadataViewModel", {})
        title = _yt_read_text(meta_vm.get("title"))
        if not title:
            return None, None
        artist = ""
        rows = meta_vm.get("metadata", {}).get("contentMetadataViewModel", {}).get("metadataRows") or []
        for row in rows:
            if not isinstance(row, dict):
                continue
            for part in row.get("metadataParts") or []:
                txt = _yt_read_text(part.get("text")) if isinstance(part, dict) else ""
                if not txt:
                    continue
                low = txt.lower()
                if "playlist" in low or "lista" in low or "actualiz" in low or "video" in low:
                    continue
                if not artist:
                    artist = txt
                    break
            if artist:
                break
        thumb = _yt_pick_thumb_sources(lv.get("contentImage"))
        badge_txt = ""
        for badge_holder in (lv.get("contentImage", {}).get("collectionThumbnailViewModel", {}).get("primaryThumbnail", {}).get("thumbnailViewModel", {}).get("overlays") or []):
            if not isinstance(badge_holder, dict):
                continue
            tbvm = badge_holder.get("thumbnailOverlayBadgeViewModel", {}).get("thumbnailBadges") or []
            for b in tbvm:
                t = _yt_read_text((b or {}).get("thumbnailBadgeViewModel", {}).get("text"))
                if t:
                    badge_txt = t
                    break
            if badge_txt:
                break
        v_count = _yt_parse_count_text(badge_txt)
        item = _make_item(
            item_id=pl_id,
            title=title,
            artist=artist or "Playlist de YouTube",
            url=f"https://www.youtube.com/playlist?list={pl_id}",
            thumbnail=thumb,
            platform="yt_music" if is_music else "youtube",
            platform_name="YT Music" if is_music else "YouTube",
            platform_color="#FF0033" if is_music else "#FF0000",
            kind="music" if is_music else "video",
            duration=0,
            views=0,
        )
        item["is_playlist"] = True
        item["video_count"] = v_count
        item["duration_text"] = f"{v_count} videos" if v_count > 0 else "Playlist"
        item["views_text"] = "Playlist"
        return item, None

    if "channelRenderer" in wrapper and isinstance(wrapper["channelRenderer"], dict):
        cr = wrapper["channelRenderer"]
        ch_id = str(cr.get("channelId") or "").strip()
        ch_name = _yt_read_text(cr.get("title"))
        _n, ch_url, _cid = _yt_extract_nav_channel({"runs": [{"text": ch_name, "navigationEndpoint": cr.get("navigationEndpoint")}]})
        if not ch_url and ch_id.startswith("UC"):
            ch_url = f"https://www.youtube.com/channel/{ch_id}"
        ch_av = _yt_pick_thumb_sources(cr.get("thumbnail"))
        subs_txt = _yt_read_text(cr.get("subscriberCountText"))
        if ch_url and ch_name:
            return None, {
                "id": ch_id,
                "name": ch_name,
                "url": ch_url,
                "avatar": ch_av,
                "subscribers_text": subs_txt,
            }

    return None, None


def _yt_parse_search_payload(data: dict, is_music: bool = False) -> tuple[list[dict], list[dict], str]:
    items: list[dict] = []
    channels: list[dict] = []
    cont_token = ""
    if not isinstance(data, dict):
        return items, channels, cont_token

    containers: list = []
    sec_list = (
        data.get("contents", {})
        .get("twoColumnSearchResultsRenderer", {})
        .get("primaryContents", {})
        .get("sectionListRenderer", {})
        .get("contents")
    )
    if isinstance(sec_list, list):
        containers.extend(sec_list)

    for cmd in data.get("onResponseReceivedCommands") or []:
        if not isinstance(cmd, dict):
            continue
        cont_items = cmd.get("appendContinuationItemsAction", {}).get("continuationItems")
        if isinstance(cont_items, list):
            containers.extend(cont_items)

    def _consume_node(node: dict):
        nonlocal cont_token
        if "continuationItemRenderer" in node and isinstance(node["continuationItemRenderer"], dict):
            tok = (
                node["continuationItemRenderer"]
                .get("continuationEndpoint", {})
                .get("continuationCommand", {})
                .get("token")
            )
            if isinstance(tok, str) and tok.strip() and not cont_token:
                cont_token = tok.strip()
            return
        if "shelfRenderer" in node and isinstance(node["shelfRenderer"], dict):
            sh_content = node["shelfRenderer"].get("content", {})
            for list_key in ("verticalListRenderer", "horizontalListRenderer"):
                sub_items = sh_content.get(list_key, {}).get("items")
                if isinstance(sub_items, list):
                    for sub in sub_items:
                        if isinstance(sub, dict):
                            _consume_node(sub)
            return
        it, ch = _yt_renderer_to_item(node, is_music=is_music)
        if it is not None:
            items.append(it)
        if ch is not None:
            channels.append(ch)

    for block in containers:
        if not isinstance(block, dict):
            continue
        if "itemSectionRenderer" in block and isinstance(block["itemSectionRenderer"], dict):
            for entry in block["itemSectionRenderer"].get("contents") or []:
                if isinstance(entry, dict):
                    _consume_node(entry)
        else:
            _consume_node(block)

    return items, channels, cont_token


def _yt_fetch_filtered_results(
    query: str,
    sp: str,
    target_count: int,
    offset: int = 0,
    is_music: bool = False,
) -> tuple[list[dict], list[dict], bool]:
    encoded_q = urllib.parse.quote_plus(query.strip())
    url = f"https://www.youtube.com/results?search_query={encoded_q}&hl=es-419"
    if sp:
        url += f"&sp={sp}"
    page_html = _yt_http_get_html(url, timeout=9)
    init_data, api_key = _yt_extract_initial_data(page_html)
    if init_data is None:
        return [], [], False

    all_items: list[dict] = []
    all_channels: list[dict] = []
    seen_ids: set[str] = set()

    p_items, p_chans, token = _yt_parse_search_payload(init_data, is_music=is_music)
    all_channels.extend(p_chans)
    for it in p_items:
        k = f"{it.get('id')}:{it.get('is_playlist', False)}"
        if k not in seen_ids:
            seen_ids.add(k)
            all_items.append(it)

    needed_total = offset + target_count + 1
    page_hops = 0
    while token and api_key and len(all_items) < needed_total and page_hops < 5:
        page_hops += 1
        try:
            cont_data = _yt_fetch_continuation(api_key, token, timeout=8)
        except Exception:
            break
        if cont_data is None:
            break
        c_items, c_chans, next_tok = _yt_parse_search_payload(cont_data, is_music=is_music)
        all_channels.extend(c_chans)
        added = 0
        for it in c_items:
            k = f"{it.get('id')}:{it.get('is_playlist', False)}"
            if k not in seen_ids:
                seen_ids.add(k)
                all_items.append(it)
                added += 1
        if not next_tok or next_tok == token or added == 0:
            token = next_tok if added > 0 else ""
            break
        token = next_tok

    sliced = all_items[offset : offset + target_count]
    has_more = len(all_items) > (offset + target_count) or bool(token)
    return sliced, all_channels, has_more


def _search_youtube_rich(
    query: str,
    limit: int,
    offset: int = 0,
    yt_filter: str = "all",
    is_music: bool = False,
) -> tuple[list[dict], bool, dict | None, int]:
    q = query.strip()
    flt = str(yt_filter or "all").strip().lower()
    if flt not in _YT_SEARCH_SP:
        flt = "all"

    safe_limit = 50 if int(limit or 0) <= 0 else max(30, int(limit))
    safe_offset = max(0, int(offset))

    if q.startswith("@") and " " not in q and len(q) >= 2 and flt in ("all", "videos"):
        items, has_more, ch_meta = _search_yt_family_detailed(q, safe_limit, is_music=is_music, offset=safe_offset)
        return items, has_more, ch_meta, safe_offset + len(items)

    if flt == "playlists":
        items, chans, has_more = _yt_fetch_filtered_results(
            q, _YT_SEARCH_SP["playlists"], target_count=max(safe_limit, 36), offset=safe_offset, is_music=is_music
        )
        matched_ch = _find_matching_channel(q, items, chans)
        return items, has_more, matched_ch, safe_offset + len(items)

    if flt == "live":
        items, chans, has_more = _yt_fetch_filtered_results(
            q, _YT_SEARCH_SP["live"], target_count=max(safe_limit, 36), offset=safe_offset, is_music=is_music
        )
        matched_ch = _find_matching_channel(q, items, chans)
        return items, has_more, matched_ch, safe_offset + len(items)

    if flt == "videos":
        tasks = [
            ("html", lambda: _yt_fetch_filtered_results(q, _YT_SEARCH_SP["videos"], target_count=max(safe_limit, 50), offset=safe_offset, is_music=is_music)),
            ("ytdlp", lambda: _search_yt_family_detailed(q, max(safe_limit, 50), is_music=is_music, offset=safe_offset)),
        ]
        html_items: list[dict] = []
        html_chans: list[dict] = []
        html_more = False
        dlp_items: list[dict] = []
        dlp_more = False
        dlp_ch: dict | None = None
        pool = ThreadPoolExecutor(max_workers=2)
        try:
            f_html = pool.submit(tasks[0][1])
            f_dlp = pool.submit(tasks[1][1])
            try:
                html_items, html_chans, html_more = f_html.result(timeout=14)
            except Exception:
                pass
            try:
                dlp_items, dlp_more, dlp_ch = f_dlp.result(timeout=16)
            except Exception:
                pass
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

        merged: list[dict] = []
        seen: set[str] = set()
        for batch in (html_items, dlp_items):
            for it in batch:
                if it.get("is_playlist"):
                    continue
                k = str(it.get("id") or it.get("url") or "").lower()
                if k and k not in seen:
                    seen.add(k)
                    merged.append(it)
        matched_ch = dlp_ch or _find_matching_channel(q, merged, html_chans)
        return merged, (html_more or dlp_more), matched_ch, safe_offset + max(safe_limit, len(dlp_items))

    # Modo "all": Más videos + Playlists relacionadas + En vivos en paralelo
    if safe_offset == 0:
        gen_items: list[dict] = []
        gen_chans: list[dict] = []
        gen_more = False
        pl_items: list[dict] = []
        live_items: list[dict] = []
        dlp_items: list[dict] = []
        dlp_more = False
        dlp_ch: dict | None = None

        pool = ThreadPoolExecutor(max_workers=4)
        try:
            f_gen = pool.submit(_yt_fetch_filtered_results, q, "", max(safe_limit, 48), 0, is_music)
            f_pl = pool.submit(_yt_fetch_filtered_results, q, _YT_SEARCH_SP["playlists"], 12, 0, is_music)
            f_live = pool.submit(_yt_fetch_filtered_results, q, _YT_SEARCH_SP["live"], 12, 0, is_music)
            f_dlp = pool.submit(_search_yt_family_detailed, q, max(safe_limit, 55), is_music, 0)
            try:
                gen_items, gen_chans, gen_more = f_gen.result(timeout=14)
            except Exception:
                pass
            try:
                pl_items, _, _ = f_pl.result(timeout=11)
            except Exception:
                pass
            try:
                live_items, _, _ = f_live.result(timeout=11)
            except Exception:
                pass
            try:
                dlp_items, dlp_more, dlp_ch = f_dlp.result(timeout=16)
            except Exception:
                pass
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

        merged: list[dict] = []
        seen: set[str] = set()

        def _push(it: dict) -> bool:
            k = f"{it.get('id', '')}:{bool(it.get('is_playlist'))}".lower()
            if not k or k in seen:
                return False
            seen.add(k)
            merged.append(it)
            return True

        # Top videos/resultados naturales primero, luego destacamos en vivos + playlists relacionadas + resto de videos
        gen_videos = [x for x in gen_items if not x.get("is_playlist")]
        gen_playlists = [x for x in gen_items if x.get("is_playlist")]
        for it in gen_videos[:6]:
            _push(it)
        for it in live_items[:4]:
            _push(it)
        for it in (gen_playlists + pl_items)[:5]:
            _push(it)
        for it in gen_videos[6:]:
            _push(it)
        for it in dlp_items:
            _push(it)
        for it in live_items[4:8]:
            _push(it)
        for it in pl_items[5:9]:
            _push(it)

        matched_ch = dlp_ch or _find_matching_channel(q, merged, gen_chans)
        return merged, (gen_more or dlp_more or len(merged) >= 25), matched_ch, max(safe_limit, len(dlp_items))

    # Paginación profunda (offset > 0) en modo "all"
    html_items: list[dict] = []
    html_chans: list[dict] = []
    html_more = False
    dlp_items: list[dict] = []
    dlp_more = False
    dlp_ch: dict | None = None
    pool = ThreadPoolExecutor(max_workers=2)
    try:
        f_html = pool.submit(_yt_fetch_filtered_results, q, "", max(safe_limit, 48), safe_offset, is_music)
        f_dlp = pool.submit(_search_yt_family_detailed, q, max(safe_limit, 50), is_music, safe_offset)
        try:
            html_items, html_chans, html_more = f_html.result(timeout=14)
        except Exception:
            pass
        try:
            dlp_items, dlp_more, dlp_ch = f_dlp.result(timeout=16)
        except Exception:
            pass
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

    merged = []
    seen = set()
    for batch in (html_items, dlp_items):
        for it in batch:
            k = f"{it.get('id', '')}:{bool(it.get('is_playlist'))}".lower()
            if k and k not in seen:
                seen.add(k)
                merged.append(it)
    matched_ch = dlp_ch or _find_matching_channel(q, merged, html_chans)
    return merged, (html_more or dlp_more), matched_ch, safe_offset + max(safe_limit, len(dlp_items))


def search_media(
    query: str,
    source: dict,
    limit: int = 40,
    use_cache: bool = True,
    offset: int = 0,
    yt_filter: str = "all",
) -> dict:
    q = query.strip()
    safe_limit = 40 if int(limit or 0) <= 0 else max(1, int(limit))
    safe_offset = max(0, int(offset))
    if q.startswith(("http://", "https://")):
        return extract_single_url(q, limit=safe_limit, offset=safe_offset)

    src_id = source.get("id", "all")
    engine = source.get("engine", src_id)
    src_name = source.get("full_name", src_id)
    flt = str(yt_filter or "all").strip().lower()
    cache_src_id = f"{src_id}|v4|{flt}" if engine == "youtube" else src_id

    if use_cache:
        cached = load_cached_search(cache_src_id, q, safe_limit, offset=safe_offset)
        if cached is not None:
            return cached

    items: list[dict] = []
    errors: list[str] = []
    has_more = False
    matched_channel: dict | None = None
    next_offset = safe_offset + safe_limit

    if engine == "all":
        yt_per_src = max(18, int(safe_limit * 0.75))
        other_per_src = max(8, safe_limit // 3)
        tasks = [
            ("YouTube", lambda: _search_yt_family_detailed(q, yt_per_src, is_music=False, offset=safe_offset)),
            ("Deezer", lambda: _search_deezer(q, other_per_src + 1, offset=safe_offset)),
            ("SoundCloud", lambda: _search_soundcloud(q, other_per_src + 1, offset=safe_offset)),
        ]
        buckets: dict[str, list[dict]] = {}
        pool = ThreadPoolExecutor(max_workers=3)
        try:
            fut_map = {pool.submit(fn): label for label, fn in tasks}
            for fut in fut_map:
                if _SHUTTING_DOWN:
                    break
                label = fut_map[fut]
                try:
                    res = fut.result(timeout=22)
                    if label == "YouTube":
                        yt_items, yt_more, yt_ch = res
                        if yt_items:
                            buckets[label] = yt_items
                        has_more = has_more or yt_more
                        if yt_ch:
                            matched_channel = yt_ch
                    else:
                        if res and len(res) > other_per_src:
                            has_more = True
                            res = res[:other_per_src]
                        if res:
                            buckets[label] = res
                except Exception as exc:
                    errors.append(f"{label}: {str(exc)[:80]}")
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

        ordered_buckets = [buckets[name] for name in ("YouTube", "Deezer", "SoundCloud") if name in buckets]
        if ordered_buckets:
            max_len = max(len(b) for b in ordered_buckets)
            max_items = max(safe_limit, 40)
            seen_keys: set[str] = set()
            for idx in range(max_len):
                for b in ordered_buckets:
                    if idx >= len(b):
                        continue
                    it = b[idx]
                    dedup_key = f"{it.get('platform')}:{it.get('id')}:{it.get('url')}".lower()
                    if dedup_key in seen_keys:
                        continue
                    seen_keys.add(dedup_key)
                    items.append(it)
                    if len(items) >= max_items:
                        break
                if len(items) >= max_items:
                    break
    elif engine == "youtube":
        items, has_more, matched_channel, next_offset = _search_youtube_rich(
            q, safe_limit, offset=safe_offset, yt_filter=flt, is_music=False
        )
    elif engine == "yt_music":
        ytm_items, ytm_more = _search_yt_music_native(q, safe_limit, offset=safe_offset)
        if ytm_items:
            items = ytm_items
            has_more = ytm_more
            matched_channel = _find_matching_channel(q, ytm_items, [])
        else:
            items, has_more, matched_channel = _search_yt_family_detailed(q, safe_limit, is_music=True, offset=safe_offset)
    elif engine == "deezer":
        raw = _search_deezer(q, safe_limit + 1, offset=safe_offset)
        has_more = len(raw) > safe_limit
        items = raw[:safe_limit]
    elif engine == "itunes":
        raw = _search_itunes(q, safe_limit + 1, offset=safe_offset)
        has_more = len(raw) > safe_limit
        items = raw[:safe_limit]
    elif engine == "soundcloud":
        raw = _search_soundcloud(q, safe_limit + 1, offset=safe_offset)
        has_more = len(raw) > safe_limit
        items = raw[:safe_limit]
    elif engine == "dailymotion":
        items, has_more = _search_dailymotion(q, safe_limit, offset=safe_offset)
    elif engine == "radio":
        items, has_more = _search_radio(q, safe_limit, offset=safe_offset)
    elif engine == "audius":
        items, has_more = _search_audius(q, safe_limit, offset=safe_offset)
    elif engine == "mixcloud":
        items, has_more = _search_mixcloud(q, safe_limit, offset=safe_offset)
    elif engine == "archive":
        items, has_more = _search_archive(q, safe_limit, offset=safe_offset)
    elif engine == "peertube":
        items, has_more = _search_peertube(q, safe_limit, offset=safe_offset)
    elif engine == "podcasts":
        items, has_more = _search_podcasts(q, safe_limit, offset=safe_offset)
    elif engine == "tiktok":
        items, has_more = _search_tiktok(q, safe_limit, offset=safe_offset)
    elif engine == "custom_json":
        raw = _search_custom_json(q, source, safe_offset + safe_limit + 1)
        has_more = len(raw) > safe_offset + safe_limit
        items = raw[safe_offset : safe_offset + safe_limit]
    else:
        raise RuntimeError(f"Motor de búsqueda no soportado: {engine}")

    if matched_channel and matched_channel.get("url") and not matched_channel.get("avatar"):
        prof = get_channel_profile(str(matched_channel["url"]))
        if prof:
            for k in ("id", "name", "handle", "avatar", "banner", "subscribers_text", "description"):
                if not matched_channel.get(k) and prof.get(k):
                    matched_channel[k] = prof[k]
    if items and not (q.startswith("@") and " " not in q):
        items = _rank_items_youtube_style(
            items,
            query=q,
            is_music=(engine in ("yt_music", "deezer", "itunes", "soundcloud", "audius", "mixcloud", "podcasts")),
            is_related=False,
        )
    _attach_cached_channel_avatars(items)

    payload = {
        "schema": JSON_SCHEMA_VERSION,
        "query": q,
        "platform": src_id,
        "platform_name": src_name,
        "generated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
        "count": len(items),
        "offset": safe_offset,
        "next_offset": next_offset,
        "has_more": has_more,
        "matched_channel": matched_channel,
        "from_cache": False,
        "warnings": errors,
        "items": items,
    }
    if items:
        save_cached_search(cache_src_id, q, safe_limit, payload, offset=safe_offset)
    return payload


MAX_STREAM_TMP_FILES = 6
MAX_REMUX_DURATION_SECONDS = 360


def _is_windows_media_backend() -> bool:
    return os.name == "nt" and os.environ.get("QT_MEDIA_BACKEND", "").strip().lower() == "windows"


def _stream_cache_key(item: dict, quality_mode: str) -> str:
    q_norm = "1080p" if quality_mode in ("", "auto") else str(quality_mode).strip().lower()
    backend_tag = "win" if _is_windows_media_backend() else "std"
    return f"{backend_tag}|{item.get('platform', '')}|{item.get('id', '')}|{item.get('url', '')}|{q_norm}"


def get_cached_stream(
    item: dict,
    ffmpeg_dir: str | None = None,
    quality_mode: str = "1080p",
) -> tuple[str, str, str] | None:
    if not isinstance(item, dict):
        return None
    key = _stream_cache_key(item, quality_mode)
    now = datetime.datetime.now().timestamp()
    with _STREAM_CACHE_LOCK:
        entry = _STREAM_CACHE.get(key)
        if entry is None:
            return None
        ts, value = entry
        if (now - ts) > STREAM_CACHE_TTL_SECONDS:
            _STREAM_CACHE.pop(key, None)
            return None
        if isinstance(value, tuple) and value and str(value[0]).startswith("file://"):
            parsed = urllib.parse.urlparse(str(value[0]))
            local_p = urllib.request.url2pathname(parsed.path)
            if not Path(local_p).is_file():
                _STREAM_CACHE.pop(key, None)
                return None
        _STREAM_CACHE.move_to_end(key)
        return value


def _store_cached_stream(item: dict, quality_mode: str, value: tuple[str, str, str]):
    key = _stream_cache_key(item, quality_mode)
    now = datetime.datetime.now().timestamp()
    with _STREAM_CACHE_LOCK:
        _STREAM_CACHE[key] = (now, value)
        _STREAM_CACHE.move_to_end(key)
        while len(_STREAM_CACHE) > MAX_STREAM_CACHE_ITEMS:
            _STREAM_CACHE.popitem(last=False)


def _run_prefetch_task(key: str, item: dict, quality_mode: str):
    try:
        with _FG_LOCK:
            busy = _ACTIVE_FG_RESOLVES > 0
        target = str(item.get("url") or "").strip()
        if not _SHUTTING_DOWN and not busy and target.startswith(("http://", "https://")):
            max_h, target_fps, _q_norm = _parse_quality_mode(quality_mode)
            _extract_formats_for_item(
                target,
                item,
                desired_h=max_h or 1080,
                desired_fps=target_fps or 30,
                prefer_windows=False,
                allow_wait_inflight=False,
            )
    except Exception:
        pass
    finally:
        with _STREAM_CACHE_LOCK:
            _STREAM_INFLIGHT.discard(key)
            ev = _STREAM_INFLIGHT_EVENTS.pop(key, None)
            if ev is not None:
                ev.set()


def _prefetch_loop():
    pf_workers = 1 if LOW_END_PC else 3
    pool = ThreadPoolExecutor(max_workers=pf_workers, thread_name_prefix="niki_pf")
    try:
        while not _SHUTTING_DOWN:
            batch: list[tuple[str, tuple[dict, str | None, str]]] = []
            with _PREFETCH_COND:
                while not _SHUTTING_DOWN and not _PREFETCH_QUEUE:
                    _PREFETCH_COND.wait(timeout=1.5)
                if _SHUTTING_DOWN:
                    _PREFETCH_QUEUE.clear()
                    break
                while _PREFETCH_QUEUE and len(batch) < pf_workers:
                    batch.append(_PREFETCH_QUEUE.popitem(last=False))
            for key, payload in batch:
                item, _ffmpeg_dir, quality_mode = payload
                pool.submit(_run_prefetch_task, key, item, quality_mode)
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def prefetch_stream(
    item: dict,
    ffmpeg_dir: str | None = None,
    quality_mode: str = "1080p",
):
    global _PREFETCH_WORKER
    if _SHUTTING_DOWN or not isinstance(item, dict):
        return
    target = str(item.get("url") or "").strip()
    if not target.startswith(("http://", "https://")):
        return
    if str(item.get("platform") or "").lower() in ("radio", "audius", "podcasts", "deezer", "itunes", "tiktok"):
        return
    with _FG_LOCK:
        if _ACTIVE_FG_RESOLVES > 0:
            return
    if _get_cached_formats_info(item) is not None:
        return
    key = _info_cache_key(item)
    with _STREAM_CACHE_LOCK:
        if _SHUTTING_DOWN or key in _STREAM_INFLIGHT:
            return
        _STREAM_INFLIGHT.add(key)
        _STREAM_INFLIGHT_EVENTS[key] = threading.Event()
    with _PREFETCH_COND:
        if _SHUTTING_DOWN:
            with _STREAM_CACHE_LOCK:
                _STREAM_INFLIGHT.discard(key)
                ev = _STREAM_INFLIGHT_EVENTS.pop(key, None)
                if ev is not None:
                    ev.set()
            return
        while len(_PREFETCH_QUEUE) >= MAX_PREFETCH_QUEUE:
            dropped_key, _ = _PREFETCH_QUEUE.popitem(last=False)
            with _STREAM_CACHE_LOCK:
                _STREAM_INFLIGHT.discard(dropped_key)
                ev = _STREAM_INFLIGHT_EVENTS.pop(dropped_key, None)
                if ev is not None:
                    ev.set()
        _PREFETCH_QUEUE[key] = (dict(item), ffmpeg_dir, quality_mode)
        if _PREFETCH_WORKER is None or not _PREFETCH_WORKER.is_alive():
            _PREFETCH_WORKER = threading.Thread(
                target=_prefetch_loop,
                daemon=True,
                name="niki_prefetch",
            )
            _PREFETCH_WORKER.start()
        _PREFETCH_COND.notify()


def _cleanup_stream_tmp(keep_path: Path | None = None, max_files: int = MAX_STREAM_TMP_FILES):
    try:
        if not STREAM_TMP_DIR.is_dir():
            return
        keep_norm = str(keep_path.resolve()) if keep_path is not None else ""
        files = [p for p in STREAM_TMP_DIR.iterdir() if p.is_file()]
        files.sort(key=lambda p: p.stat().st_mtime)
        while len(files) > max_files:
            cand = files.pop(0)
            if keep_norm and str(cand.resolve()) == keep_norm:
                continue
            try:
                cand.unlink(missing_ok=True)
            except OSError:
                pass
    except OSError:
        pass


def stop_active_remux():
    with _ACTIVE_REMUX_LOCK:
        procs = list(_ACTIVE_REMUX_PROCS)
        _ACTIVE_REMUX_PROCS.clear()
    for proc in procs:
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=1.2)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=0.8)
                except Exception:
                    pass


def shutdown_media_network():
    global _SHUTTING_DOWN
    _SHUTTING_DOWN = True
    stop_active_remux()
    with _PREFETCH_COND:
        _PREFETCH_QUEUE.clear()
        _PREFETCH_COND.notify_all()
    with _STREAM_CACHE_LOCK:
        _STREAM_INFLIGHT.clear()
        for ev in _STREAM_INFLIGHT_EVENTS.values():
            ev.set()
        _STREAM_INFLIGHT_EVENTS.clear()
        _STREAM_CACHE.clear()
    with _STREAM_PAIR_CACHE_LOCK:
        _STREAM_PAIR_CACHE.clear()
        _FORMATS_INFO_CACHE.clear()
        _QUALITIES_CACHE.clear()
    with _CHANNEL_CACHE_LOCK:
        for ev in _CHANNEL_INFLIGHT_EVENTS.values():
            ev.set()
        _CHANNEL_INFLIGHT_EVENTS.clear()
        _CHANNEL_CACHE.clear()
    with _BOT_CACHE_LOCK:
        _BOT_BLOCK_CACHE.clear()
    with _TT_URLS_CACHE_LOCK:
        _TT_URLS_CACHE.clear()
    _PW_FEED_CACHE.clear()
    _cleanup_stream_tmp(keep_path=None, max_files=0)


def _is_valid_media_format(f: dict) -> bool:
    if not isinstance(f, dict):
        return False
    url = str(f.get("url") or "").strip()
    if not url.startswith(("http://", "https://")):
        return False
    if f.get("has_drm"):
        return False
    ext = str(f.get("ext") or "").lower()
    proto = str(f.get("protocol") or "").lower()
    vcodec = str(f.get("vcodec") or "none").lower()
    if ext == "mhtml" or proto == "mhtml" or vcodec == "images":
        return False
    return True


def _video_codec_score(vcodec: str) -> int:
    vc = (vcodec or "").lower()
    if vc.startswith("avc") or "h264" in vc:
        return 3
    if vc.startswith("vp9") or vc.startswith("vp09"):
        return 2
    if vc.startswith("hev") or vc.startswith("hvc") or "h265" in vc:
        return 1
    if vc.startswith("av01") or "av1" in vc:
        return 0
    return 1


def _select_muxed_video(formats: list[dict], max_h: int, prefer_progressive: bool = False) -> dict | None:
    candidates = []
    for f in formats:
        if not _is_valid_media_format(f):
            continue
        vcodec = str(f.get("vcodec") or "none").lower()
        acodec = str(f.get("acodec") or "none").lower()
        if vcodec == "none" or acodec == "none":
            continue
        try:
            height = int(f.get("height") or 0)
        except (TypeError, ValueError):
            height = 0
        if height <= 0:
            continue
        ext = str(f.get("ext") or "").lower()
        proto = str(f.get("protocol") or "").lower()
        try:
            tbr = float(f.get("tbr") or 0.0)
        except (TypeError, ValueError):
            tbr = 0.0
        within = 1 if height <= max_h else 0
        c_score = _video_codec_score(vcodec)
        is_https = 1 if proto in ("http", "https") else 0
        is_mp4 = 1 if ext == "mp4" else 0
        sort_h = height if within else -height
        if prefer_progressive:
            candidates.append((1 if (is_https and is_mp4) else 0, is_https, within, 1 if c_score >= 2 else 0, sort_h, c_score, tbr, f))
        else:
            candidates.append((within, 1 if c_score >= 2 else 0, sort_h, c_score, is_https, is_mp4, tbr, f))
    if not candidates:
        return None
    candidates.sort(key=lambda x: x[:-1], reverse=True)
    return candidates[0][-1]


def _select_video_only(formats: list[dict], max_h: int) -> dict | None:
    candidates = []
    for f in formats:
        if not _is_valid_media_format(f):
            continue
        vcodec = str(f.get("vcodec") or "none").lower()
        acodec = str(f.get("acodec") or "none").lower()
        if vcodec == "none" or acodec != "none":
            continue
        try:
            height = int(f.get("height") or 0)
        except (TypeError, ValueError):
            height = 0
        if height <= 0:
            continue
        c_score = _video_codec_score(vcodec)
        if c_score == 0:
            continue
        ext = str(f.get("ext") or "").lower()
        proto = str(f.get("protocol") or "").lower()
        try:
            tbr = float(f.get("tbr") or f.get("vbr") or 0.0)
        except (TypeError, ValueError):
            tbr = 0.0
        within = 1 if height <= max_h else 0
        is_h264 = 1 if c_score == 3 else 0
        is_mp4 = 1 if ext == "mp4" else 0
        is_https = 1 if proto in ("http", "https") else 0
        sort_h = height if within else -height
        candidates.append((within, is_h264, is_mp4, is_https, sort_h, c_score, tbr, f))
    if not candidates:
        return None
    candidates.sort(key=lambda x: x[:-1], reverse=True)
    return candidates[0][-1]


def _select_audio_only(formats: list[dict]) -> dict | None:
    candidates = []
    for f in formats:
        if not _is_valid_media_format(f):
            continue
        vcodec = str(f.get("vcodec") or "none").lower()
        acodec = str(f.get("acodec") or "none").lower()
        if vcodec != "none" or acodec == "none":
            continue
        ext = str(f.get("ext") or "").lower()
        proto = str(f.get("protocol") or "").lower()
        try:
            abr = float(f.get("abr") or f.get("tbr") or 0.0)
        except (TypeError, ValueError):
            abr = 0.0
        is_aac = 1 if ("mp4a" in acodec or "aac" in acodec or ext == "m4a") else 0
        is_https = 1 if proto in ("http", "https") else 0
        candidates.append((is_aac, is_https, abr, f))
    if not candidates:
        return None
    candidates.sort(key=lambda x: x[:-1], reverse=True)
    return candidates[0][-1]


def _ffmpeg_headers_str(headers: dict | None) -> str:
    if not isinstance(headers, dict) or not headers:
        return ""
    lines = [f"{k}: {v}" for k, v in headers.items() if k and v]
    return ("\r\n".join(lines) + "\r\n") if lines else ""


def _remux_av_to_mp4(
    video_fmt: dict,
    audio_fmt: dict,
    ffmpeg_dir: str,
    cache_id: str,
    max_h: int,
) -> Path | None:
    ffmpeg_exe = Path(ffmpeg_dir) / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg")
    if not ffmpeg_exe.is_file():
        return None

    STREAM_TMP_DIR.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha1(f"{cache_id}|{max_h}|{video_fmt.get('format_id')}|{audio_fmt.get('format_id')}".encode("utf-8")).hexdigest()[:16]
    out_final = STREAM_TMP_DIR / f"mh_{digest}.mp4"
    if out_final.is_file() and out_final.stat().st_size > 100_000:
        return out_final

    out_tmp = STREAM_TMP_DIR / f"mh_{digest}.{os.getpid()}.{threading.get_ident()}.tmp.mp4"
    v_url = str(video_fmt.get("url") or "").strip()
    a_url = str(audio_fmt.get("url") or "").strip()
    if not v_url or not a_url:
        return None

    acodec = str(audio_fmt.get("acodec") or "").lower()
    a_ext = str(audio_fmt.get("ext") or "").lower()
    audio_copy_ok = ("mp4a" in acodec or "aac" in acodec or a_ext == "m4a")

    cmd: list[str] = [str(ffmpeg_exe), "-y", "-nostdin", "-loglevel", "error"]
    v_hdr = _ffmpeg_headers_str(video_fmt.get("http_headers"))
    if v_hdr:
        cmd.extend(["-headers", v_hdr])
    cmd.extend(["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "2", "-i", v_url])

    a_hdr = _ffmpeg_headers_str(audio_fmt.get("http_headers"))
    if a_hdr:
        cmd.extend(["-headers", a_hdr])
    cmd.extend(["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "2", "-i", a_url])

    cmd.extend(["-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy"])
    if audio_copy_ok:
        cmd.extend(["-c:a", "copy"])
    else:
        cmd.extend(["-c:a", "aac", "-b:a", "160k"])
    cmd.extend(["-shortest", "-movflags", "+faststart", str(out_tmp)])

    stop_active_remux()
    kwargs: dict = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    kwargs.update(win_silent_subprocess_kwargs())

    with _ACTIVE_REMUX_LOCK:
        if _SHUTTING_DOWN:
            return None
        proc = subprocess.Popen(cmd, **kwargs)
        _ACTIVE_REMUX_PROCS.add(proc)
    try:
        proc.wait(timeout=45)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
            proc.wait(timeout=1.5)
        except Exception:
            pass
        try:
            out_tmp.unlink(missing_ok=True)
        except OSError:
            pass
        return None
    finally:
        if proc.poll() is None:
            try:
                proc.kill()
                proc.wait(timeout=1.0)
            except Exception:
                pass
        with _ACTIVE_REMUX_LOCK:
            _ACTIVE_REMUX_PROCS.discard(proc)

    if proc.returncode == 0 and out_tmp.is_file() and out_tmp.stat().st_size > 100_000:
        os.replace(out_tmp, out_final)
        _cleanup_stream_tmp(keep_path=out_final)
        return out_final

    try:
        out_tmp.unlink(missing_ok=True)
    except OSError:
        pass
    return None


_YDL_TLS = threading.local()


def _extract_info_with_formats(
    target: str,
    ffmpeg_dir: str | None = None,
    player_clients: list[str] | None = None,
    fast_skip: bool = False,
    audio_only: bool = False,
    cookie_file: Path | None = None,
    cookie_browser: str | None = None,
    force_ipv4: bool = False,
) -> dict | None:
    import yt_dlp

    is_tt = _is_tiktok_url(target)
    cache_key = (
        tuple(player_clients) if player_clients else None,
        bool(fast_skip),
        bool(audio_only),
        "" if is_tt else (str(cookie_file) if cookie_file is not None else ""),
        "" if is_tt else str(cookie_browser or ""),
        bool(force_ipv4),
        "nocookie" if is_tt else _get_cookies_signature(),
        _YTDLP_LAST_UPDATE_TS,
    )
    ydl_pool: dict | None = getattr(_YDL_TLS, "pool", None)
    if ydl_pool is None:
        ydl_pool = {}
        _YDL_TLS.pool = ydl_pool

    ydl = ydl_pool.get(cache_key)
    if ydl is None:
        ydl_opts = _base_ytdlp_opts(timeout=6, ffmpeg_dir=None)
        ydl_opts["retries"] = 0
        ydl_opts["extractor_retries"] = 0
        ydl_opts["noplaylist"] = True
        ydl_opts["format"] = "bv*+ba/b/best"
        ydl_opts["ignore_no_formats_error"] = True
        if force_ipv4:
            ydl_opts["source_address"] = "0.0.0.0"
        if is_tt:
            ydl_opts.pop("cookiefile", None)
            ydl_opts.pop("cookiesfrombrowser", None)
        elif cookie_file is not None or cookie_browser:
            apply_ytdlp_auth_opts(
                ydl_opts,
                cookie_file=cookie_file,
                cookie_browser=cookie_browser,
                use_default_file=False,
            )

        skip_list = ["translated_subs", "dash", "hls"]
        yt_args: dict = {"skip": skip_list}
        if player_clients:
            yt_args["player_client"] = player_clients
        if fast_skip:
            yt_args["player_skip"] = ["webpage", "configs", "js"]
        ydl_opts["extractor_args"] = {"youtube": yt_args}

        ydl = yt_dlp.YoutubeDL(ydl_opts)
        max_ydl_pool = 1 if LOW_END_PC else 3
        if len(ydl_pool) >= max_ydl_pool:
            old_k = next(iter(ydl_pool))
            old_ydl = ydl_pool.pop(old_k, None)
            if old_ydl is not None:
                try:
                    old_ydl.close()
                except Exception:
                    pass
        ydl_pool[cache_key] = ydl

    try:
        info = ydl.extract_info(target, download=False)
        return info if isinstance(info, dict) else None
    except Exception:
        stale = ydl_pool.pop(cache_key, None)
        if stale is not None:
            try:
                stale.close()
            except Exception:
                pass
        raise


def _count_format_kinds(formats: list[dict]) -> tuple[int, int, int]:
    mux_cnt = 0
    vo_cnt = 0
    ao_cnt = 0
    for f in formats:
        if not _is_valid_media_format(f):
            continue
        vc = str(f.get("vcodec") or "none").lower()
        ac = str(f.get("acodec") or "none").lower()
        if vc != "none" and ac != "none":
            mux_cnt += 1
        elif vc != "none":
            vo_cnt += 1
        elif ac != "none":
            ao_cnt += 1
    return mux_cnt, vo_cnt, ao_cnt


def _has_active_yt_cookies() -> bool:
    if get_ytdlp_cookies_file() is not None:
        return True
    _, browser_pref = _read_cookie_config()
    if browser_pref == "none":
        return False
    with _COOKIE_LOCK:
        return bool(_WORKING_COOKIE_BROWSER)


def _get_preferred_ipv4() -> bool:
    with _YT_CLIENT_LOCK:
        return bool(_PREFERRED_YT_FORCE_IPV4)


def _get_yt_client_candidates(
    prefer_windows: bool,
    has_cookies: bool | None = None,
) -> list[list[str] | None]:
    if has_cookies is None:
        has_cookies = _has_active_yt_cookies()
    if has_cookies:
        return [
            None,
            ["tv_downgraded", "web"],
            ["web_embedded"],
            ["web_safari"],
        ]
    defaults: list[list[str] | None] = [
        ["web_embedded"],
        ["web_safari"],
        ["tv_samsung", "visionos"],
        ["mweb"],
        ["android"],
    ]
    if prefer_windows:
        return [None, *defaults]
    with _YT_CLIENT_LOCK:
        primary = list(_PREFERRED_YT_CLIENTS) if _PREFERRED_YT_CLIENTS else None
    ordered: list[list[str] | None] = []
    if primary is not None:
        ordered.append(primary)
    if None not in ordered:
        ordered.append(None)
    for cand in defaults:
        if cand not in ordered:
            ordered.append(cand)
    return ordered


def _promote_yt_clients(clients: list[str] | None, force_ipv4: bool | None = None):
    global _PREFERRED_YT_CLIENTS, _PREFERRED_YT_FORCE_IPV4
    with _YT_CLIENT_LOCK:
        _PREFERRED_YT_CLIENTS = list(clients) if clients else None
        if force_ipv4 is not None:
            _PREFERRED_YT_FORCE_IPV4 = bool(force_ipv4)


def resolve_playable_stream(
    item: dict,
    ffmpeg_dir: str | None = None,
    quality_mode: str = "auto",
    use_cache: bool = True,
    allow_remux: bool = True,
) -> tuple[str, str, str]:
    """
    Resuelve un stream directo compatible con QMediaPlayer priorizando el cliente funcional más rápido
    y evitando m3u8_native cuando QT_MEDIA_BACKEND=windows está activo.
    quality_mode: 'auto' | '1080p' | '720p' | '480p' | '360p' | 'audio'
    """
    global _ACTIVE_FG_RESOLVES
    q_norm = "1080p" if quality_mode in ("", "auto") else str(quality_mode).strip().lower()
    prefer_windows = _is_windows_media_backend()

    if use_cache:
        cached = get_cached_stream(item, ffmpeg_dir=ffmpeg_dir, quality_mode=q_norm)
        if cached is not None:
            return cached

    is_foreground = bool(allow_remux)
    if is_foreground and use_cache:
        key = _stream_cache_key(item, q_norm)
        with _STREAM_CACHE_LOCK:
            inflight_ev = _STREAM_INFLIGHT_EVENTS.get(key)
        if inflight_ev is not None:
            inflight_ev.wait(timeout=8.0)
            cached = get_cached_stream(item, ffmpeg_dir=ffmpeg_dir, quality_mode=q_norm)
            if cached is not None:
                return cached

    if is_foreground:
        with _FG_LOCK:
            _ACTIVE_FG_RESOLVES += 1

    t0 = datetime.datetime.now().timestamp()
    try:
        kind = item.get("kind", "video")
        if q_norm == "audio":
            kind = "music"
        title = item.get("title", "media")
        target = item.get("url", "")
        dl_query = item.get("download_query", "")
        preview = item.get("stream_direct", "")
        yt_candidates = _get_yt_client_candidates(prefer_windows)

        if item.get("platform") == "tiktok" or _is_tiktok_url(target):
            if target and _is_tiktok_url(target):
                local_uri, resolved_kind, resolved_title = _resolve_tiktok_playable_local(
                    item,
                    target,
                    ffmpeg_dir=ffmpeg_dir,
                    audio_only=(kind == "music"),
                )
                result = (local_uri, resolved_kind, resolved_title)
                if use_cache:
                    _store_cached_stream(item, q_norm, result)
                return result
            if preview and preview.startswith(("http://", "https://")):
                result = (preview, "music" if kind == "music" else "video", title)
                if use_cache:
                    _store_cached_stream(item, q_norm, result)
                return result

        if preview and item.get("platform") in ("radio", "audius", "podcasts") and preview.startswith(("http://", "https://")):
            result = (preview, "music", title)
            if use_cache:
                _store_cached_stream(item, q_norm, result)
            return result

        if preview and item.get("platform") in ("deezer", "itunes"):
            if dl_query:
                try:
                    if ensure_ytdlp_installed():
                        info = _extract_info_with_formats(
                            dl_query,
                            player_clients=yt_candidates[0],
                            fast_skip=False,
                            audio_only=True,
                        )
                        entries = info.get("entries") if isinstance(info, dict) else None
                        entry = entries[0] if entries else info
                        if isinstance(entry, dict):
                            a_fmt = _select_audio_only(list(entry.get("formats") or []))
                            a_url = str((a_fmt or {}).get("url") or entry.get("url") or "").strip()
                            if a_url:
                                result = (a_url, "music", str(entry.get("title") or title))
                                if use_cache:
                                    _store_cached_stream(item, q_norm, result)
                                return result
                except Exception:
                    pass
            result = (preview, "music", f"{title} (preview)")
            if use_cache:
                _store_cached_stream(item, q_norm, result)
            return result

        if not target:
            if preview:
                result = (preview, "music", title)
                if use_cache:
                    _store_cached_stream(item, q_norm, result)
                return result
            raise RuntimeError("Este resultado no tiene URL reproducible.")

        if not ensure_ytdlp_installed():
            raise RuntimeError("No se pudo cargar yt-dlp para resolver el stream.")

        is_yt = "youtu" in target.lower()
        if is_yt:
            bot_cached = _get_cached_bot_error(target)
            if bot_cached:
                raise RuntimeError(bot_cached)

        prefer_ipv4 = _get_preferred_ipv4()
        if is_yt:
            attempt_pairs: list[tuple[list[str] | None, bool]] = [(None, prefer_ipv4)]
            if not prefer_ipv4:
                attempt_pairs.append((None, True))
            for batch in yt_candidates:
                if batch is None:
                    continue
                pair = (batch, True)
                if pair not in attempt_pairs:
                    attempt_pairs.append(pair)
        else:
            attempt_pairs = [(None, False)]

        info: dict | None = None
        formats: list[dict] = []
        resolved_title = title
        used_client = "default"
        hit_bot_check = False

        if kind == "music":
            audio_fmt: dict | None = None
            for batch, force_v4 in attempt_pairs:
                try:
                    cand_info = _extract_info_with_formats(
                        target,
                        player_clients=batch,
                        fast_skip=False,
                        audio_only=True,
                        force_ipv4=force_v4,
                    )
                    if isinstance(cand_info, dict):
                        if info is None:
                            info = cand_info
                        cand_formats = list(cand_info.get("formats") or [])
                        cand_a = _select_audio_only(cand_formats)
                        if cand_a:
                            info = cand_info
                            formats = cand_formats
                            audio_fmt = cand_a
                            used_client = (",".join(batch) if batch else "default") + ("+ipv4" if force_v4 else "")
                            resolved_title = str(cand_info.get("title") or resolved_title)
                            _clear_cached_bot_error(target)
                            if not prefer_windows:
                                _promote_yt_clients(batch, force_ipv4=force_v4)
                            break
                except Exception as exc:
                    if is_yt and is_ytdlp_bot_error(exc):
                        hit_bot_check = True
                    continue

            if hit_bot_check and not audio_fmt and is_yt and get_ytdlp_cookies_file() is None:
                for browser in _get_cookie_browser_fallbacks():
                    if _SHUTTING_DOWN:
                        break
                    try:
                        cand_info = _extract_info_with_formats(
                            target,
                            player_clients=None,
                            fast_skip=False,
                            audio_only=True,
                            cookie_browser=browser,
                            force_ipv4=True,
                        )
                    except Exception as exc:
                        if _is_cookie_db_error(exc):
                            _mark_cookie_browser_failed(browser)
                        continue
                    if isinstance(cand_info, dict):
                        cand_formats = list(cand_info.get("formats") or [])
                        cand_a = _select_audio_only(cand_formats)
                        if cand_a:
                            _mark_cookie_browser_working(browser)
                            _clear_cached_bot_error(target)
                            _promote_yt_clients(None, force_ipv4=True)
                            info = cand_info
                            formats = cand_formats
                            audio_fmt = cand_a
                            used_client = f"default+{browser}+ipv4"
                            resolved_title = str(cand_info.get("title") or resolved_title)
                            print(f"[Niki] Sesion YouTube verificada con cookies de {browser}")
                            break

            if hit_bot_check and not audio_fmt and is_yt and auto_update_ytdlp():
                for batch in (None, ["web_embedded"], ["web_safari"], ["mweb"]):
                    if _SHUTTING_DOWN:
                        break
                    try:
                        cand_info = _extract_info_with_formats(
                            target,
                            player_clients=batch,
                            fast_skip=False,
                            audio_only=True,
                            force_ipv4=True,
                        )
                        if isinstance(cand_info, dict):
                            cand_formats = list(cand_info.get("formats") or [])
                            cand_a = _select_audio_only(cand_formats)
                            if cand_a:
                                info = cand_info
                                formats = cand_formats
                                audio_fmt = cand_a
                                used_client = (",".join(batch) if batch else "default") + "+upd+ipv4"
                                resolved_title = str(cand_info.get("title") or resolved_title)
                                _clear_cached_bot_error(target)
                                _promote_yt_clients(batch, force_ipv4=True)
                                break
                    except Exception:
                        continue

            if audio_fmt and audio_fmt.get("url"):
                result = (str(audio_fmt["url"]), "music", resolved_title)
                if use_cache:
                    _store_cached_stream(item, q_norm, result)
                elapsed = datetime.datetime.now().timestamp() - t0
                print(
                    f"[Niki] audio listo en {elapsed:.2f}s | client={used_client} "
                    f"itag={audio_fmt.get('format_id')} ({audio_fmt.get('protocol')})"
                )
                return result
            fallback_url = str((info or {}).get("url") or "").strip()
            if fallback_url:
                result = (fallback_url, "music", resolved_title)
                if use_cache:
                    _store_cached_stream(item, q_norm, result)
                return result
            if hit_bot_check:
                bot_msg = _build_bot_error_message()
                _set_cached_bot_error(target, bot_msg)
                print(f"[Niki] YouTube bloqueo anti-bot para: {target}")
                raise RuntimeError(bot_msg)
            raise RuntimeError("No se encontró un flujo de audio compatible.")

        max_h = 1080
        if q_norm == "720p":
            max_h = 720
        elif q_norm == "480p":
            max_h = 480
        elif q_norm == "360p":
            max_h = 360

        muxed_fmt: dict | None = None
        v_only_fmt: dict | None = None
        a_only_fmt: dict | None = None

        for batch, force_v4 in attempt_pairs:
            try:
                cand_info = _extract_info_with_formats(
                    target,
                    player_clients=batch,
                    fast_skip=False,
                    audio_only=False,
                    force_ipv4=force_v4,
                )
                if not isinstance(cand_info, dict) or not cand_info.get("formats"):
                    continue
                if info is None:
                    info = cand_info
                cand_formats = list(cand_info.get("formats") or [])
                cand_muxed = _select_muxed_video(cand_formats, max_h, prefer_progressive=prefer_windows)
                cand_v = _select_video_only(cand_formats, max_h)
                cand_a = _select_audio_only(cand_formats)

                has_progressive = (
                    cand_muxed is not None
                    and str(cand_muxed.get("protocol") or "").lower() in ("http", "https")
                    and str(cand_muxed.get("ext") or "").lower() == "mp4"
                )
                if prefer_windows:
                    if has_progressive or (cand_v and cand_a):
                        info = cand_info
                        formats = cand_formats
                        muxed_fmt = cand_muxed
                        v_only_fmt = cand_v
                        a_only_fmt = cand_a
                        used_client = (",".join(batch) if batch else "default") + ("+ipv4" if force_v4 else "")
                        resolved_title = str(cand_info.get("title") or resolved_title)
                        _clear_cached_bot_error(target)
                        _promote_yt_clients(batch, force_ipv4=force_v4)
                        break
                    if muxed_fmt is None and cand_muxed is not None:
                        info = cand_info
                        formats = cand_formats
                        muxed_fmt = cand_muxed
                        used_client = (",".join(batch) if batch else "default") + ("+ipv4" if force_v4 else "")
                        resolved_title = str(cand_info.get("title") or resolved_title)
                else:
                    if cand_muxed is not None or (cand_v and cand_a):
                        info = cand_info
                        formats = cand_formats
                        muxed_fmt = cand_muxed
                        v_only_fmt = cand_v
                        a_only_fmt = cand_a
                        used_client = (",".join(batch) if batch else "default") + ("+ipv4" if force_v4 else "")
                        resolved_title = str(cand_info.get("title") or resolved_title)
                        _clear_cached_bot_error(target)
                        if cand_muxed is not None:
                            _promote_yt_clients(batch, force_ipv4=force_v4)
                        break
            except Exception as exc:
                if is_yt and is_ytdlp_bot_error(exc):
                    hit_bot_check = True
                continue

        if hit_bot_check and not formats and is_yt and get_ytdlp_cookies_file() is None:
            for browser in _get_cookie_browser_fallbacks():
                if _SHUTTING_DOWN:
                    break
                try:
                    cand_info = _extract_info_with_formats(
                        target,
                        player_clients=None,
                        fast_skip=False,
                        audio_only=False,
                        cookie_browser=browser,
                        force_ipv4=True,
                    )
                except Exception as exc:
                    if _is_cookie_db_error(exc):
                        _mark_cookie_browser_failed(browser)
                    continue
                if isinstance(cand_info, dict) and cand_info.get("formats"):
                    cand_formats = list(cand_info.get("formats") or [])
                    cand_muxed = _select_muxed_video(cand_formats, max_h, prefer_progressive=prefer_windows)
                    cand_v = _select_video_only(cand_formats, max_h)
                    cand_a = _select_audio_only(cand_formats)
                    if cand_muxed is not None or (cand_v and cand_a):
                        _mark_cookie_browser_working(browser)
                        _clear_cached_bot_error(target)
                        _promote_yt_clients(None, force_ipv4=True)
                        info = cand_info
                        formats = cand_formats
                        muxed_fmt = cand_muxed
                        v_only_fmt = cand_v
                        a_only_fmt = cand_a
                        used_client = f"default+{browser}+ipv4"
                        resolved_title = str(cand_info.get("title") or resolved_title)
                        print(f"[Niki] Sesion YouTube verificada con cookies de {browser}")
                        break

        if hit_bot_check and not formats and is_yt and auto_update_ytdlp():
            for batch in (None, ["web_embedded"], ["web_safari"], ["mweb"]):
                if _SHUTTING_DOWN:
                    break
                try:
                    cand_info = _extract_info_with_formats(
                        target,
                        player_clients=batch,
                        fast_skip=False,
                        audio_only=False,
                        force_ipv4=True,
                    )
                    if isinstance(cand_info, dict) and cand_info.get("formats"):
                        cand_formats = list(cand_info.get("formats") or [])
                        cand_muxed = _select_muxed_video(cand_formats, max_h, prefer_progressive=prefer_windows)
                        cand_v = _select_video_only(cand_formats, max_h)
                        cand_a = _select_audio_only(cand_formats)
                        if cand_muxed is not None or (cand_v and cand_a):
                            info = cand_info
                            formats = cand_formats
                            muxed_fmt = cand_muxed
                            v_only_fmt = cand_v
                            a_only_fmt = cand_a
                            used_client = (",".join(batch) if batch else "default") + "+upd+ipv4"
                            resolved_title = str(cand_info.get("title") or resolved_title)
                            _clear_cached_bot_error(target)
                            _promote_yt_clients(batch, force_ipv4=True)
                            break
                except Exception:
                    continue

        if hit_bot_check and not formats:
            bot_msg = _build_bot_error_message()
            _set_cached_bot_error(target, bot_msg)
            print(f"[Niki] YouTube bloqueo anti-bot para: {target}")
            raise RuntimeError(bot_msg)

        dur_s = int(float((info or {}).get("duration") or item.get("duration") or 0))
        if (
            prefer_windows
            and allow_remux
            and ffmpeg_dir
            and v_only_fmt is not None
            and a_only_fmt is not None
            and 0 < dur_s <= MAX_REMUX_DURATION_SECONDS
        ):
            remux_path = _remux_av_to_mp4(
                v_only_fmt,
                a_only_fmt,
                ffmpeg_dir,
                str(item.get("id") or resolved_title),
                max_h,
            )
            if remux_path is not None and remux_path.is_file():
                result = (remux_path.resolve().as_uri(), "video", resolved_title)
                if use_cache:
                    _store_cached_stream(item, q_norm, result)
                elapsed = datetime.datetime.now().timestamp() - t0
                print(f"[Niki] video remux MP4 listo en {elapsed:.2f}s | client={used_client} {max_h}p")
                return result

        if formats and use_cache:
            _store_cached_formats_info(item, resolved_title, formats)

        if muxed_fmt and muxed_fmt.get("url"):
            result = (str(muxed_fmt["url"]), "video", resolved_title)
            if use_cache:
                _store_cached_stream(item, q_norm, result)
            elapsed = datetime.datetime.now().timestamp() - t0
            mux_cnt, vo_cnt, ao_cnt = _count_format_kinds(formats)
            print(
                f"[Niki] video listo en {elapsed:.2f}s | client={used_client} "
                f"itag={muxed_fmt.get('format_id')} {muxed_fmt.get('height')}p "
                f"{muxed_fmt.get('ext')} ({muxed_fmt.get('protocol')}) "
                f"[total={len(formats)}, muxed={mux_cnt}, v_only={vo_cnt}, a_only={ao_cnt}]"
            )
            return result

        if (
            allow_remux
            and ffmpeg_dir
            and v_only_fmt is not None
            and a_only_fmt is not None
            and (dur_s == 0 or dur_s <= MAX_REMUX_DURATION_SECONDS)
        ):
            remux_path = _remux_av_to_mp4(
                v_only_fmt,
                a_only_fmt,
                ffmpeg_dir,
                str(item.get("id") or resolved_title),
                max_h,
            )
            if remux_path is not None and remux_path.is_file():
                result = (remux_path.resolve().as_uri(), "video", resolved_title)
                if use_cache:
                    _store_cached_stream(item, q_norm, result)
                return result

        audio_fmt = _select_audio_only(formats)
        if audio_fmt and audio_fmt.get("url"):
            result = (str(audio_fmt["url"]), "music", resolved_title)
            if use_cache:
                _store_cached_stream(item, q_norm, result)
            return result

        stream_url = str((info or {}).get("url") or "").strip()
        if not stream_url:
            raise RuntimeError("No se encontró un flujo directo compatible.")
        vcodec = str((info or {}).get("vcodec") or "none").lower()
        resolved_kind = "music" if vcodec == "none" else "video"
        result = (stream_url, resolved_kind, resolved_title)
        if use_cache:
            _store_cached_stream(item, q_norm, result)
        return result
    finally:
        if is_foreground:
            with _FG_LOCK:
                _ACTIVE_FG_RESOLVES = max(0, _ACTIVE_FG_RESOLVES - 1)


_COMPACT_FMT_KEYS = (
    "format_id",
    "url",
    "ext",
    "protocol",
    "vcodec",
    "acodec",
    "width",
    "height",
    "fps",
    "tbr",
    "vbr",
    "abr",
    "has_drm",
)


def _pair_cache_key(item: dict, quality_mode: str, allow_slave_audio: bool) -> str:
    mode_tag = "slave" if allow_slave_audio else "single"
    return f"{_stream_cache_key(item, quality_mode)}|{mode_tag}"


def _info_cache_key(item: dict) -> str:
    return f"{item.get('platform', '')}|{item.get('id', '')}|{item.get('url', '')}"


def _parse_quality_mode(quality_mode: str) -> tuple[int, int, str]:
    q = str(quality_mode or "1080p").strip().lower()
    if q in ("", "auto"):
        return 1080, 30, "1080p"
    if q == "audio":
        return 0, 0, "audio"
    if q == "4k":
        return 2160, 30, "2160p"
    if q == "2k":
        return 1440, 30, "1440p"
    m = re.match(r"^(\d{3,4})p(\d{2})?$", q)
    if m:
        h = max(144, min(4320, int(m.group(1))))
        fps = int(m.group(2)) if m.group(2) else 30
        return h, fps, q
    return 1080, 30, "1080p"


def _effective_video_height(f: dict) -> int:
    try:
        w = int(f.get("width") or 0)
    except (TypeError, ValueError):
        w = 0
    try:
        h = int(f.get("height") or 0)
    except (TypeError, ValueError):
        h = 0
    if w > 0 and h > 0:
        return min(w, h)
    return h


def _snap_height(raw_h: int) -> int:
    for std_h in (4320, 2160, 1440, 1080, 720, 480, 360, 240, 144):
        if abs(raw_h - std_h) <= max(8, int(std_h * 0.04)):
            return std_h
    return raw_h


def _quality_badge_for_height(height: int) -> str:
    if height >= 4320:
        return "8K"
    if height >= 2160:
        return "4K"
    if height >= 1440:
        return "2K"
    if height >= 720:
        return "HD"
    return ""


def _format_quality_label(f: dict | None, fallback_h: int = 0) -> str:
    if not isinstance(f, dict):
        return f"{fallback_h}p" if fallback_h > 0 else "Video"
    raw_h = _effective_video_height(f)
    norm_h = _snap_height(raw_h) if raw_h > 0 else fallback_h
    try:
        fps = int(round(float(f.get("fps") or 0)))
    except (TypeError, ValueError):
        fps = 0
    if norm_h <= 0:
        return "Video"
    return f"{norm_h}p60" if fps >= 48 else f"{norm_h}p"


def _select_video_only_for_quality(formats: list[dict], max_h: int, target_fps: int) -> dict | None:
    candidates = []
    want_high_fps = target_fps >= 48
    for f in formats:
        if not _is_valid_media_format(f):
            continue
        vcodec = str(f.get("vcodec") or "none").lower()
        acodec = str(f.get("acodec") or "none").lower()
        if vcodec == "none" or acodec != "none":
            continue
        raw_h = _effective_video_height(f)
        if raw_h <= 0:
            continue
        norm_h = _snap_height(raw_h)
        c_score = _video_codec_score(vcodec)
        non_av1 = 1 if c_score > 0 else 0
        try:
            fps = int(round(float(f.get("fps") or 0)))
        except (TypeError, ValueError):
            fps = 0
        ext = str(f.get("ext") or "").lower()
        proto = str(f.get("protocol") or "").lower()
        try:
            tbr = float(f.get("tbr") or f.get("vbr") or 0.0)
        except (TypeError, ValueError):
            tbr = 0.0
        within = 1 if norm_h <= max_h else 0
        sort_h = norm_h if within else -norm_h
        fps_match = (1 if fps >= 48 else 0) if want_high_fps else (1 if fps < 48 else 0)
        is_h264 = 1 if c_score == 3 else 0
        is_https = 1 if proto in ("http", "https") else 0
        is_mp4 = 1 if ext == "mp4" else 0
        candidates.append((within, non_av1, sort_h, fps_match, is_h264, is_https, is_mp4, c_score, tbr, f))
    if not candidates:
        return None
    candidates.sort(key=lambda x: x[:-1], reverse=True)
    return candidates[0][-1]


def _select_muxed_for_quality(
    formats: list[dict],
    max_h: int,
    target_fps: int,
    prefer_progressive: bool = False,
) -> dict | None:
    candidates = []
    want_high_fps = target_fps >= 48
    for f in formats:
        if not _is_valid_media_format(f):
            continue
        vcodec = str(f.get("vcodec") or "none").lower()
        acodec = str(f.get("acodec") or "none").lower()
        if vcodec == "none" or acodec == "none":
            continue
        raw_h = _effective_video_height(f)
        if raw_h <= 0:
            continue
        norm_h = _snap_height(raw_h)
        c_score = _video_codec_score(vcodec)
        non_av1 = 1 if c_score > 0 else 0
        try:
            fps = int(round(float(f.get("fps") or 0)))
        except (TypeError, ValueError):
            fps = 0
        ext = str(f.get("ext") or "").lower()
        proto = str(f.get("protocol") or "").lower()
        try:
            tbr = float(f.get("tbr") or 0.0)
        except (TypeError, ValueError):
            tbr = 0.0
        within = 1 if norm_h <= max_h else 0
        sort_h = norm_h if within else -norm_h
        fps_match = (1 if fps >= 48 else 0) if want_high_fps else (1 if fps < 48 else 0)
        is_https = 1 if proto in ("http", "https") else 0
        is_mp4 = 1 if ext == "mp4" else 0
        if prefer_progressive:
            candidates.append((1 if (is_https and is_mp4) else 0, is_https, within, non_av1, sort_h, fps_match, c_score, tbr, f))
        else:
            candidates.append((within, non_av1, sort_h, fps_match, 1 if c_score >= 2 else 0, is_https, is_mp4, c_score, tbr, f))
    if not candidates:
        return None
    candidates.sort(key=lambda x: x[:-1], reverse=True)
    return candidates[0][-1]


def _get_cached_formats_info(item: dict) -> tuple[str, list[dict]] | None:
    key = _info_cache_key(item)
    now = datetime.datetime.now().timestamp()
    with _STREAM_PAIR_CACHE_LOCK:
        entry = _FORMATS_INFO_CACHE.get(key)
        if entry is None:
            return None
        ts, title, formats = entry
        if (now - ts) > STREAM_CACHE_TTL_SECONDS:
            _FORMATS_INFO_CACHE.pop(key, None)
            return None
        _FORMATS_INFO_CACHE.move_to_end(key)
        return title, list(formats)


def _store_cached_formats_info(item: dict, title: str, formats: list[dict]):
    key = _info_cache_key(item)
    now = datetime.datetime.now().timestamp()
    compact: list[dict] = []
    for f in formats:
        if not isinstance(f, dict):
            continue
        slim = {k: f[k] for k in _COMPACT_FMT_KEYS if k in f}
        if slim:
            compact.append(slim)
    with _STREAM_PAIR_CACHE_LOCK:
        _FORMATS_INFO_CACHE[key] = (now, title, compact)
        _FORMATS_INFO_CACHE.move_to_end(key)
        while len(_FORMATS_INFO_CACHE) > MAX_STREAM_CACHE_ITEMS:
            _FORMATS_INFO_CACHE.popitem(last=False)


def get_stream_user_agent(_stream_url: str, default_ua: str = "") -> str:
    return default_ua or HTTP_UA


def _extract_formats_for_item(
    target: str,
    item: dict,
    desired_h: int = 1080,
    desired_fps: int = 30,
    prefer_windows: bool = False,
    allow_wait_inflight: bool = True,
) -> tuple[str, list[dict], str]:
    _YT_LOCAL.last_bot_error = ""
    cached = _get_cached_formats_info(item)
    if cached is not None:
        c_title, c_formats = cached
        if c_formats:
            return c_title, c_formats, "cache"

    if allow_wait_inflight:
        ikey = _info_cache_key(item)
        with _STREAM_CACHE_LOCK:
            inflight_ev = _STREAM_INFLIGHT_EVENTS.get(ikey)
        if inflight_ev is not None:
            inflight_ev.wait(timeout=4.0)
            cached = _get_cached_formats_info(item)
            if cached is not None:
                c_title, c_formats = cached
                if c_formats:
                    return c_title, c_formats, "cache"

    best_title = str(item.get("title") or "media")
    if _SHUTTING_DOWN:
        return best_title, [], ""

    is_yt = "youtu" in target.lower()
    if is_yt:
        bot_cached = _get_cached_bot_error(target)
        if bot_cached:
            _YT_LOCAL.last_bot_error = bot_cached
            return best_title, [], ""

    if not ensure_ytdlp_installed():
        return best_title, [], ""

    client_batches: list[list[str] | None] = _get_yt_client_candidates(prefer_windows) if is_yt else [None]
    best_formats: list[dict] = []
    best_client = "default"
    best_score = (-1, -1, -1)
    hit_bot_check = False

    t_start = time.monotonic()
    tries = 0

    def _evaluate_info(cand_info: dict, label: str) -> bool:
        nonlocal best_score, best_formats, best_title, best_client
        cand_formats = list(cand_info.get("formats") or [])
        if not cand_formats:
            raw_url = str(cand_info.get("url") or "").strip()
            if raw_url.startswith(("http://", "https://")):
                cand_formats = [
                    {
                        "url": raw_url,
                        "ext": str(cand_info.get("ext") or "mp4"),
                        "vcodec": str(cand_info.get("vcodec") or "avc1"),
                        "acodec": str(cand_info.get("acodec") or "mp4a"),
                        "height": int(cand_info.get("height") or 720),
                        "width": int(cand_info.get("width") or 1280),
                        "fps": cand_info.get("fps") or 30,
                        "protocol": "https",
                    }
                ]
        if not cand_formats:
            return False

        cand_v = _select_video_only_for_quality(cand_formats, desired_h, desired_fps)
        cand_a = _select_audio_only(cand_formats)
        cand_m = _select_muxed_for_quality(cand_formats, desired_h, desired_fps, prefer_progressive=prefer_windows)

        max_avail_h = 0
        for f in cand_formats:
            if not _is_valid_media_format(f):
                continue
            vc = str(f.get("vcodec") or "none").lower()
            if vc == "none":
                continue
            fh = _snap_height(_effective_video_height(f))
            if fh > max_avail_h:
                max_avail_h = fh

        has_pair = 1 if (cand_v is not None and cand_a is not None) else 0
        achieved_h = 0
        achieved_fps = 0
        if has_pair and cand_v is not None:
            achieved_h = _snap_height(_effective_video_height(cand_v))
            try:
                achieved_fps = int(round(float(cand_v.get("fps") or 0)))
            except (TypeError, ValueError):
                achieved_fps = 0
        elif cand_m is not None:
            achieved_h = _snap_height(_effective_video_height(cand_m))
            try:
                achieved_fps = int(round(float(cand_m.get("fps") or 0)))
            except (TypeError, ValueError):
                achieved_fps = 0

        score = (achieved_h, has_pair, achieved_fps, max_avail_h, len(cand_formats))
        if score > best_score:
            best_score = score
            best_formats = cand_formats
            best_title = str(cand_info.get("title") or best_title)
            best_client = label

        if has_pair:
            return True
        if cand_m is not None and achieved_h >= min(desired_h, max_avail_h or desired_h):
            return True
        return False

    prefer_ipv4 = _get_preferred_ipv4()
    if is_yt:
        attempt_pairs: list[tuple[list[str] | None, bool]] = []
        primary_batch = client_batches[0] if client_batches else None
        attempt_pairs.append((primary_batch, prefer_ipv4))
        if not prefer_ipv4:
            attempt_pairs.append((primary_batch, True))
        for batch in client_batches:
            pair = (batch, True)
            if pair not in attempt_pairs:
                attempt_pairs.append(pair)
    else:
        attempt_pairs = [(None, False)]

    for batch, force_v4 in attempt_pairs:
        if _SHUTTING_DOWN:
            break
        tries += 1
        try:
            cand_info = _extract_info_with_formats(
                target,
                player_clients=batch,
                fast_skip=False,
                audio_only=False,
                force_ipv4=force_v4,
            )
        except Exception as exc:
            if is_yt and is_ytdlp_bot_error(exc):
                hit_bot_check = True
            continue
        if not isinstance(cand_info, dict):
            continue
        label = (",".join(batch) if batch else "default") + ("+ipv4" if force_v4 else "")
        if _evaluate_info(cand_info, label):
            _clear_cached_bot_error(target)
            if not prefer_windows:
                _promote_yt_clients(batch, force_ipv4=force_v4)
            break

    if hit_bot_check and not best_formats and is_yt and get_ytdlp_cookies_file() is None:
        for browser in _get_cookie_browser_fallbacks():
            if _SHUTTING_DOWN:
                break
            tries += 1
            try:
                cand_info = _extract_info_with_formats(
                    target,
                    player_clients=None,
                    fast_skip=False,
                    audio_only=False,
                    cookie_browser=browser,
                    force_ipv4=True,
                )
            except Exception as exc:
                if _is_cookie_db_error(exc):
                    _mark_cookie_browser_failed(browser)
                continue
            if isinstance(cand_info, dict):
                _evaluate_info(cand_info, f"default+{browser}+ipv4")
                if best_formats:
                    _mark_cookie_browser_working(browser)
                    _clear_cached_bot_error(target)
                    _promote_yt_clients(None, force_ipv4=True)
                    print(f"[Niki] Sesion YouTube verificada con cookies de {browser}")
                    break

    if hit_bot_check and not best_formats and is_yt:
        threading.Thread(
            target=auto_update_ytdlp,
            daemon=True,
            name="niki_ytdlp_upd",
        ).start()

    elapsed = time.monotonic() - t_start
    if best_formats:
        _clear_cached_bot_error(target)
        _store_cached_formats_info(item, best_title, best_formats)
        print(f"[Niki] formatos en {elapsed:.2f}s | client={best_client} | intentos={tries} | formatos={len(best_formats)}")
    elif hit_bot_check:
        bot_msg = _build_bot_error_message()
        _set_cached_bot_error(target, bot_msg)
        _YT_LOCAL.last_bot_error = bot_msg
        print(f"[Niki] YouTube bloqueo anti-bot ({elapsed:.2f}s, {tries} intentos): {target}")
    return best_title, best_formats, best_client


def get_cached_stream_pair(
    item: dict,
    quality_mode: str = "1080p",
    allow_slave_audio: bool = True,
) -> tuple[str, str, str, str, str] | None:
    if not isinstance(item, dict):
        return None
    if not allow_slave_audio:
        cached = get_cached_stream(item, quality_mode=quality_mode)
        if cached is None:
            return None
        s_url, s_kind, s_title = cached
        _, _, norm_q = _parse_quality_mode(quality_mode)
        label = "Audio" if s_kind == "music" else norm_q.upper()
        return s_url, "", s_kind, s_title, label

    key = _pair_cache_key(item, quality_mode, allow_slave_audio=True)
    now = datetime.datetime.now().timestamp()
    with _STREAM_PAIR_CACHE_LOCK:
        entry = _STREAM_PAIR_CACHE.get(key)
        if entry is None:
            return None
        ts, value = entry
        if (now - ts) > STREAM_CACHE_TTL_SECONDS:
            _STREAM_PAIR_CACHE.pop(key, None)
            return None
        if isinstance(value, tuple) and value and str(value[0]).startswith("file://"):
            parsed = urllib.parse.urlparse(str(value[0]))
            local_p = urllib.request.url2pathname(parsed.path)
            if not Path(local_p).is_file():
                _STREAM_PAIR_CACHE.pop(key, None)
                return None
        _STREAM_PAIR_CACHE.move_to_end(key)
        return value


def _store_cached_stream_pair(
    item: dict,
    quality_mode: str,
    allow_slave_audio: bool,
    value: tuple[str, str, str, str, str],
):
    key = _pair_cache_key(item, quality_mode, allow_slave_audio=allow_slave_audio)
    now = datetime.datetime.now().timestamp()
    with _STREAM_PAIR_CACHE_LOCK:
        _STREAM_PAIR_CACHE[key] = (now, value)
        _STREAM_PAIR_CACHE.move_to_end(key)
        while len(_STREAM_PAIR_CACHE) > MAX_STREAM_CACHE_ITEMS:
            _STREAM_PAIR_CACHE.popitem(last=False)


def resolve_playable_stream_pair(
    item: dict,
    ffmpeg_dir: str | None = None,
    quality_mode: str = "1080p",
    use_cache: bool = True,
    allow_slave_audio: bool = True,
) -> tuple[str, str, str, str, str]:
    global _ACTIVE_FG_RESOLVES
    max_h, target_fps, q_norm = _parse_quality_mode(quality_mode)

    if use_cache:
        cached = get_cached_stream_pair(item, quality_mode=q_norm, allow_slave_audio=allow_slave_audio)
        if cached is not None:
            return cached

    if not allow_slave_audio:
        s_url, s_kind, s_title = resolve_playable_stream(
            item,
            ffmpeg_dir=ffmpeg_dir,
            quality_mode=q_norm,
            use_cache=use_cache,
            allow_remux=True,
        )
        label = "Audio" if s_kind == "music" else q_norm
        res = (s_url, "", s_kind, s_title, label)
        if use_cache:
            _store_cached_stream_pair(item, q_norm, False, res)
        return res

    with _FG_LOCK:
        _ACTIVE_FG_RESOLVES += 1

    t0 = datetime.datetime.now().timestamp()
    try:
        kind = item.get("kind", "video")
        if q_norm == "audio":
            kind = "music"

        title = str(item.get("title") or "media")
        target = str(item.get("url") or "").strip()
        preview = str(item.get("stream_direct") or "").strip()

        if item.get("platform") == "tiktok" or _is_tiktok_url(target):
            if target and _is_tiktok_url(target):
                local_uri, resolved_kind, resolved_title = _resolve_tiktok_playable_local(
                    item,
                    target,
                    ffmpeg_dir=ffmpeg_dir,
                    audio_only=(kind == "music"),
                )
                res = (local_uri, "", resolved_kind, resolved_title, "Audio" if kind == "music" else "HD")
                if use_cache:
                    _store_cached_stream_pair(item, q_norm, True, res)
                return res
            if preview and preview.startswith(("http://", "https://")):
                res = (preview, "", "music" if kind == "music" else "video", title, "Audio" if kind == "music" else "HD")
                if use_cache:
                    _store_cached_stream_pair(item, q_norm, True, res)
                return res

        if kind == "music" or item.get("platform") in ("radio", "audius", "podcasts", "deezer", "itunes"):
            s_url, s_kind, s_title = resolve_playable_stream(
                item,
                ffmpeg_dir=ffmpeg_dir,
                quality_mode="audio" if kind == "music" else q_norm,
                use_cache=use_cache,
                allow_remux=False,
            )
            label = "Audio" if s_kind == "music" else q_norm
            res = (s_url, "", s_kind, s_title, label)
            if use_cache:
                _store_cached_stream_pair(item, q_norm, True, res)
            return res

        if not target:
            if preview:
                res = (preview, "", "music", title, "Audio")
                if use_cache:
                    _store_cached_stream_pair(item, q_norm, True, res)
                return res
            raise RuntimeError("Este resultado no tiene URL reproducible.")

        resolved_title, formats, used_client = _extract_formats_for_item(
            target,
            item,
            desired_h=max_h,
            desired_fps=target_fps,
            prefer_windows=False,
        )
        bot_err = str(getattr(_YT_LOCAL, "last_bot_error", "") or "")
        if not formats and bot_err:
            raise RuntimeError(bot_err)

        v_only = _select_video_only_for_quality(formats, max_h, target_fps)
        a_only = _select_audio_only(formats)
        muxed = _select_muxed_for_quality(formats, max_h, target_fps, prefer_progressive=False)

        v_h = _snap_height(_effective_video_height(v_only)) if v_only is not None else 0
        m_h = _snap_height(_effective_video_height(muxed)) if muxed is not None else 0
        try:
            v_fps = int(round(float((v_only or {}).get("fps") or 0)))
        except (TypeError, ValueError):
            v_fps = 0
        try:
            m_fps = int(round(float((muxed or {}).get("fps") or 0)))
        except (TypeError, ValueError):
            m_fps = 0

        m_proto = str((muxed or {}).get("protocol") or "").lower()
        m_progressive = m_proto in ("http", "https")

        use_muxed = False
        if muxed is not None and muxed.get("url"):
            if v_only is None or a_only is None:
                use_muxed = True
            elif m_progressive and m_h >= v_h and ((target_fps < 48) or (m_fps >= 48) or (v_fps < 48)):
                use_muxed = True

        if use_muxed and muxed is not None:
            actual_label = _format_quality_label(muxed, max_h)
            res = (str(muxed["url"]), "", "video", resolved_title, actual_label)
            if use_cache:
                _store_cached_stream_pair(item, q_norm, True, res)
            elapsed = datetime.datetime.now().timestamp() - t0
            print(f"[Niki] stream muxed listo en {elapsed:.2f}s | client={used_client} {actual_label}")
            return res

        if v_only is not None and v_only.get("url") and a_only is not None and a_only.get("url"):
            actual_label = _format_quality_label(v_only, max_h)
            res = (str(v_only["url"]), str(a_only["url"]), "video", resolved_title, actual_label)
            if use_cache:
                _store_cached_stream_pair(item, q_norm, True, res)
            elapsed = datetime.datetime.now().timestamp() - t0
            print(
                f"[Niki] stream dual listo en {elapsed:.2f}s | client={used_client} "
                f"{actual_label} ({v_only.get('vcodec')}) + audio ({a_only.get('acodec')})"
            )
            return res

        if a_only is not None and a_only.get("url"):
            res = (str(a_only["url"]), "", "music", resolved_title, "Audio")
            if use_cache:
                _store_cached_stream_pair(item, q_norm, True, res)
            return res

        s_url, s_kind, s_title = resolve_playable_stream(
            item,
            ffmpeg_dir=ffmpeg_dir,
            quality_mode=q_norm,
            use_cache=use_cache,
            allow_remux=False,
        )
        res = (s_url, "", s_kind, s_title, q_norm if s_kind == "video" else "Audio")
        if use_cache:
            _store_cached_stream_pair(item, q_norm, True, res)
        return res
    finally:
        with _FG_LOCK:
            _ACTIVE_FG_RESOLVES = max(0, _ACTIVE_FG_RESOLVES - 1)


def get_available_stream_qualities(item: dict) -> list[dict]:
    if not isinstance(item, dict):
        return []
    if str(item.get("local_path") or "").strip():
        return []

    platform = str(item.get("platform") or "").lower()
    if platform in ("radio", "audius", "podcasts", "deezer", "itunes"):
        return [{"key": "audio", "label": "Solo Audio", "badge": "HQ", "height": 0, "fps": 0}]
    if platform == "tiktok":
        return [
            {"key": "1080p", "label": "HD Original", "badge": "TT", "height": 1080, "fps": 30},
            {"key": "audio", "label": "Solo Audio", "badge": "HQ", "height": 0, "fps": 0},
        ]

    key = _info_cache_key(item)
    now = datetime.datetime.now().timestamp()
    with _STREAM_PAIR_CACHE_LOCK:
        cached_q = _QUALITIES_CACHE.get(key)
        if cached_q is not None:
            ts, opts = cached_q
            if (now - ts) <= STREAM_CACHE_TTL_SECONDS:
                _QUALITIES_CACHE.move_to_end(key)
                return list(opts)
            _QUALITIES_CACHE.pop(key, None)

    target = str(item.get("url") or "").strip()
    if not target.startswith(("http://", "https://")):
        return []

    _title, formats, _used = _extract_formats_for_item(
        target,
        item,
        desired_h=2160,
        desired_fps=60,
        prefer_windows=False,
    )
    if not formats:
        return []

    buckets: dict[tuple[int, int], dict] = {}
    has_audio = False
    for f in formats:
        if not _is_valid_media_format(f):
            continue
        vc = str(f.get("vcodec") or "none").lower()
        ac = str(f.get("acodec") or "none").lower()
        if ac != "none":
            has_audio = True
        if vc == "none":
            continue
        raw_h = _effective_video_height(f)
        if raw_h < 144:
            continue
        norm_h = _snap_height(raw_h)
        try:
            fps = int(round(float(f.get("fps") or 0)))
        except (TypeError, ValueError):
            fps = 0
        fps_bucket = 60 if fps >= 48 else 30
        q_key = f"{norm_h}p60" if fps_bucket == 60 else f"{norm_h}p"
        buckets[(norm_h, fps_bucket)] = {
            "key": q_key,
            "label": q_key,
            "badge": _quality_badge_for_height(norm_h),
            "height": norm_h,
            "fps": fps_bucket,
        }

    options = [
        buckets[k]
        for k in sorted(buckets.keys(), key=lambda pair: (pair[0], pair[1]), reverse=True)
    ]
    if has_audio or not options:
        options.append({"key": "audio", "label": "Solo Audio", "badge": "HQ", "height": 0, "fps": 0})

    with _STREAM_PAIR_CACHE_LOCK:
        _QUALITIES_CACHE[key] = (now, list(options))
        _QUALITIES_CACHE.move_to_end(key)
        while len(_QUALITIES_CACHE) > MAX_STREAM_CACHE_ITEMS:
            _QUALITIES_CACHE.popitem(last=False)
    return options


class LibraryStore:
    """Biblioteca local JSON: favoritos, historial, suscripciones, búsquedas y estadísticas persistentes."""

    _IGNORED_ARTISTS = {
        "",
        "desconocido",
        "local",
        "música local",
        "musica local",
        "video local",
        "canal",
        "youtube",
        "youtube music",
        "tiktok",
    }

    def __init__(self):
        ensure_storage_dirs()
        self.data = {
            "favorites": [],
            "history": [],
            "recent_queries": [],
            "channels": [],
            "stats": self._empty_stats(),
        }
        self.load()

    @staticmethod
    def _empty_stats() -> dict:
        return {
            "total_plays": 0,
            "total_listen_sec": 0,
            "artist_plays": {},
            "platform_plays": {},
            "daily_plays": {},
        }

    def _ensure_stats_struct(self) -> dict:
        stats = self.data.get("stats")
        if not isinstance(stats, dict):
            stats = self._empty_stats()
            self.data["stats"] = stats
        if not isinstance(stats.get("artist_plays"), dict):
            stats["artist_plays"] = {}
        if not isinstance(stats.get("platform_plays"), dict):
            stats["platform_plays"] = {}
        if not isinstance(stats.get("daily_plays"), dict):
            stats["daily_plays"] = {}
        try:
            stats["total_plays"] = max(0, int(stats.get("total_plays") or 0))
        except (TypeError, ValueError):
            stats["total_plays"] = 0
        try:
            stats["total_listen_sec"] = max(0, int(stats.get("total_listen_sec") or 0))
        except (TypeError, ValueError):
            stats["total_listen_sec"] = 0
        return stats

    def _backfill_stats_from_history(self):
        stats = self._ensure_stats_struct()
        history = self.data.get("history") or []
        if not history or stats["total_plays"] > 0 or stats["artist_plays"]:
            return
        for it in history:
            if not isinstance(it, dict):
                continue
            try:
                p_cnt = max(1, int(it.get("play_count") or 1))
            except (TypeError, ValueError):
                p_cnt = 1
            self._record_play_stats(it, plays_inc=p_cnt, count_daily=False)
        self.save()

    def _record_play_stats(self, item: dict, plays_inc: int = 1, count_daily: bool = True):
        stats = self._ensure_stats_struct()
        inc = max(1, int(plays_inc or 1))
        try:
            dur = max(0, int(float(item.get("duration") or 0)))
        except (TypeError, ValueError):
            dur = 0

        stats["total_plays"] += inc
        stats["total_listen_sec"] += dur * inc

        if count_daily:
            today_key = datetime.date.today().isoformat()
            daily = stats["daily_plays"]
            try:
                prev_day = max(0, int(daily.get(today_key) or 0))
            except (TypeError, ValueError):
                prev_day = 0
            daily[today_key] = prev_day + inc
            if len(daily) > 365:
                cutoff = (datetime.date.today() - datetime.timedelta(days=365)).isoformat()
                stats["daily_plays"] = {k: v for k, v in daily.items() if str(k) >= cutoff}

        pname = str(item.get("platform_name") or item.get("platform") or "Otro").strip()
        pcolor = str(item.get("platform_color") or "#0B57D0").strip()
        pkey = pname.lower()
        p_entry = stats["platform_plays"].get(pkey)
        if not isinstance(p_entry, dict):
            p_entry = {"name": pname, "color": pcolor, "count": 0}
            stats["platform_plays"][pkey] = p_entry
        p_entry["name"] = pname
        if pcolor:
            p_entry["color"] = pcolor
        try:
            p_entry["count"] = max(0, int(p_entry.get("count") or 0)) + inc
        except (TypeError, ValueError):
            p_entry["count"] = inc

        raw_artist = str(item.get("artist") or "").strip()
        a_key = raw_artist.lower()
        if a_key and a_key not in self._IGNORED_ARTISTS:
            now_iso = datetime.datetime.now().isoformat(timespec="seconds")
            a_entry = stats["artist_plays"].get(a_key)
            if not isinstance(a_entry, dict):
                a_entry = {
                    "key": a_key,
                    "name": raw_artist,
                    "plays": 0,
                    "duration_sec": 0,
                    "channel_url": "",
                    "avatar": "",
                    "subscribers_text": "",
                    "fallback_thumb": "",
                    "sample_url": "",
                    "platform": "",
                    "platform_name": "",
                    "platform_color": "",
                    "last_played_at": now_iso,
                }
                stats["artist_plays"][a_key] = a_entry
            try:
                a_entry["plays"] = max(0, int(a_entry.get("plays") or 0)) + inc
            except (TypeError, ValueError):
                a_entry["plays"] = inc
            try:
                a_entry["duration_sec"] = max(0, int(a_entry.get("duration_sec") or 0)) + (dur * inc)
            except (TypeError, ValueError):
                a_entry["duration_sec"] = dur * inc
            a_entry["last_played_at"] = now_iso
            if item.get("channel_url"):
                a_entry["channel_url"] = _normalize_channel_base_url(str(item["channel_url"]))
            if item.get("channel_avatar"):
                a_entry["avatar"] = str(item["channel_avatar"]).strip()
            if item.get("channel_subscribers_text"):
                a_entry["subscribers_text"] = str(item["channel_subscribers_text"]).strip()
            if item.get("thumbnail"):
                a_entry["fallback_thumb"] = str(item["thumbnail"]).strip()
            item_url = str(item.get("url") or "").strip()
            if item_url and ("youtu" in item_url.lower() or not a_entry.get("sample_url")):
                a_entry["sample_url"] = item_url
            if item.get("platform"):
                a_entry["platform"] = str(item["platform"]).strip()
            if item.get("platform_name"):
                a_entry["platform_name"] = str(item["platform_name"]).strip()
            if item.get("platform_color"):
                a_entry["platform_color"] = str(item["platform_color"]).strip()

            if len(stats["artist_plays"]) > 240:
                sorted_keys = sorted(
                    stats["artist_plays"].keys(),
                    key=lambda k: (
                        int((stats["artist_plays"][k] or {}).get("plays") or 0),
                        str((stats["artist_plays"][k] or {}).get("last_played_at") or ""),
                    ),
                    reverse=True,
                )[:200]
                stats["artist_plays"] = {k: stats["artist_plays"][k] for k in sorted_keys}

    def load(self):
        if LIBRARY_FILE.is_file():
            try:
                loaded = json.loads(LIBRARY_FILE.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    for k in ("favorites", "history", "recent_queries", "channels"):
                        if isinstance(loaded.get(k), list):
                            self.data[k] = loaded[k]
                    if isinstance(loaded.get("stats"), dict):
                        self.data["stats"] = loaded["stats"]
            except Exception:
                pass
        self._ensure_stats_struct()
        self._backfill_stats_from_history()

    @staticmethod
    def _channel_key(channel_url: str) -> str:
        return _normalize_channel_base_url(channel_url).lower()

    def is_subscribed(self, channel_url: str) -> bool:
        key = self._channel_key(channel_url)
        if not key:
            return False
        return any(self._channel_key(str(c.get("url") or "")) == key for c in self.data.get("channels", []))

    def toggle_subscription(self, channel: dict) -> bool:
        ch_url = _normalize_channel_base_url(str(channel.get("url") or ""))
        key = self._channel_key(ch_url)
        if not key:
            return False
        ch_list = self.data.setdefault("channels", [])
        for i, existing in enumerate(ch_list):
            if self._channel_key(str(existing.get("url") or "")) == key:
                ch_list.pop(i)
                self.save()
                return False
        entry = {
            "id": str(channel.get("id") or ""),
            "name": str(channel.get("name") or "Canal"),
            "handle": str(channel.get("handle") or ""),
            "url": ch_url,
            "avatar": str(channel.get("avatar") or ""),
            "banner": str(channel.get("banner") or ""),
            "subscribers_text": str(channel.get("subscribers_text") or ""),
        }
        ch_list.insert(0, entry)
        self.data["channels"] = ch_list[:150]
        self.save()
        return True

    def get_subscriptions(self) -> list[dict]:
        enriched: list[dict] = []
        for raw in self.data.get("channels", []):
            if not isinstance(raw, dict):
                continue
            entry = dict(raw)
            ch_url = str(entry.get("url") or "").strip()
            if ch_url and (not entry.get("avatar") or not entry.get("subscribers_text")):
                prof = _peek_cached_channel_profile(ch_url)
                if prof:
                    if prof.get("avatar") and not entry.get("avatar"):
                        entry["avatar"] = prof["avatar"]
                    if prof.get("subscribers_text") and not entry.get("subscribers_text"):
                        entry["subscribers_text"] = prof["subscribers_text"]
                    if prof.get("name") and not entry.get("name"):
                        entry["name"] = prof["name"]
            enriched.append(entry)
        return enriched

    _ALIAS_NOISE_SUFFIXES = (
        "official",
        "oficial",
        "channel",
        "canal",
        "music",
        "musica",
        "vevo",
        "tv",
    )

    @classmethod
    def _artist_slugs(cls, raw_name: str) -> tuple[str, str]:
        cleaned = str(raw_name or "").strip().lstrip("@").translate(_ACCENT_TABLE).lower()
        alnum = "".join(ch for ch in cleaned if ch.isalnum())
        alpha = "".join(ch for ch in cleaned if ch.isalpha())
        for suf in cls._ALIAS_NOISE_SUFFIXES:
            if len(alpha) >= len(suf) + 7 and alpha.endswith(suf):
                alpha = alpha[: -len(suf)]
                break
        return alnum, alpha

    @classmethod
    def _artist_name_quality(cls, raw_name: str) -> tuple[int, int, int]:
        name = str(raw_name or "").strip()
        no_at = 1 if (name and not name.startswith("@")) else 0
        has_space = 1 if " " in name else 0
        has_upper = 1 if any(ch.isupper() for ch in name) else 0
        return (no_at, has_space, has_upper)

    @classmethod
    def _same_creator_entry(cls, a: dict, b: dict) -> bool:
        url_a = _normalize_channel_base_url(str(a.get("channel_url") or "")).lower()
        url_b = _normalize_channel_base_url(str(b.get("channel_url") or "")).lower()
        if url_a and url_b and url_a == url_b:
            return True

        alnum_a, alpha_a = cls._artist_slugs(str(a.get("name") or a.get("key") or ""))
        alnum_b, alpha_b = cls._artist_slugs(str(b.get("name") or b.get("key") or ""))
        if alnum_a and alnum_b and alnum_a == alnum_b:
            return True
        if len(alpha_a) >= 7 and len(alpha_b) >= 7 and alpha_a == alpha_b:
            return True
        return False

    def _merge_artist_group(self, base: dict, extra: dict) -> dict:
        base_url = str(base.get("channel_url") or "").strip()
        extra_url = str(extra.get("channel_url") or "").strip()
        base_is_yt = "youtube.com" in base_url.lower()
        extra_is_yt = "youtube.com" in extra_url.lower()

        if extra_is_yt and not base_is_yt:
            base["channel_url"] = extra_url
            base["key"] = str(extra.get("key") or base.get("key") or "")
            if extra.get("platform"):
                base["platform"] = extra["platform"]
            if extra.get("platform_name"):
                base["platform_name"] = extra["platform_name"]
            if extra.get("platform_color"):
                base["platform_color"] = extra["platform_color"]
            if extra.get("sample_url"):
                base["sample_url"] = extra["sample_url"]
        elif not base_url and extra_url:
            base["channel_url"] = extra_url

        if self._artist_name_quality(str(extra.get("name") or "")) > self._artist_name_quality(str(base.get("name") or "")):
            base["name"] = str(extra.get("name") or base.get("name") or "")

        if (extra.get("subscribers_text") and not base.get("subscribers_text")) or (
            extra_is_yt and not base_is_yt and extra.get("avatar")
        ):
            if extra.get("avatar"):
                base["avatar"] = str(extra["avatar"]).strip()
            if extra.get("subscribers_text"):
                base["subscribers_text"] = str(extra["subscribers_text"]).strip()
        elif not base.get("avatar") and extra.get("avatar"):
            base["avatar"] = str(extra["avatar"]).strip()

        if not base.get("fallback_thumb") and extra.get("fallback_thumb"):
            base["fallback_thumb"] = str(extra["fallback_thumb"]).strip()
        if not base.get("sample_url") and extra.get("sample_url"):
            base["sample_url"] = str(extra["sample_url"]).strip()

        base["plays"] = max(0, int(base.get("plays") or 0)) + max(0, int(extra.get("plays") or 0))
        base["favs"] = max(0, int(base.get("favs") or 0)) + max(0, int(extra.get("favs") or 0))
        base["duration_sec"] = max(0, int(base.get("duration_sec") or 0)) + max(0, int(extra.get("duration_sec") or 0))

        seen_item_keys = {self._item_key(it) for it in (base.get("items") or []) if isinstance(it, dict)}
        merged_items = list(base.get("items") or [])
        for it in (extra.get("items") or []):
            if not isinstance(it, dict):
                continue
            ik = self._item_key(it)
            if ik not in seen_item_keys:
                seen_item_keys.add(ik)
                merged_items.append(it)
        base["items"] = merged_items

        aliases = list(base.get("aliases") or [base.get("key")])
        for ak in [extra.get("key"), *(extra.get("aliases") or [])]:
            if ak and ak not in aliases:
                aliases.append(ak)
        base["aliases"] = aliases
        return base

    def update_artist_profile(self, artist_key: str, profile: dict):
        key = str(artist_key or "").strip().lower()
        if not key or not isinstance(profile, dict):
            return
        stats = self._ensure_stats_struct()
        target_ch = _normalize_channel_base_url(str(profile.get("channel_url") or "")).lower()
        changed = False
        for a_key, entry in stats["artist_plays"].items():
            if not isinstance(entry, dict):
                continue
            entry_ch = _normalize_channel_base_url(str(entry.get("channel_url") or "")).lower()
            if a_key != key and not (target_ch and entry_ch and entry_ch == target_ch):
                continue
            for src_k, dst_k in (
                ("name", "name"),
                ("channel_url", "channel_url"),
                ("avatar", "avatar"),
                ("subscribers_text", "subscribers_text"),
            ):
                val = str(profile.get(src_k) or "").strip()
                if val and entry.get(dst_k) != val:
                    entry[dst_k] = _normalize_channel_base_url(val) if dst_k == "channel_url" else val
                    changed = True
        if changed:
            self.save()

    def get_home_insights(self, limit_artists: int = 8) -> dict:
        stats = self._ensure_stats_struct()
        history = list(self.data.get("history") or [])
        favorites = list(self.data.get("favorites") or [])
        subs = self.get_subscriptions()

        artist_map: dict[str, dict] = {}
        for a_key, saved in stats["artist_plays"].items():
            if not isinstance(saved, dict) or a_key in self._IGNORED_ARTISTS:
                continue
            ent = dict(saved)
            ent["key"] = a_key
            ent["plays"] = max(0, int(ent.get("plays") or 0))
            ent["favs"] = 0
            ent["duration_sec"] = max(0, int(ent.get("duration_sec") or 0))
            ent["items"] = []
            artist_map[a_key] = ent

        def _ensure_artist(it: dict) -> dict | None:
            raw_name = str(it.get("artist") or "").strip()
            a_key = raw_name.lower()
            if not a_key or a_key in self._IGNORED_ARTISTS:
                return None
            ent = artist_map.get(a_key)
            if ent is None:
                ent = {
                    "key": a_key,
                    "name": raw_name,
                    "plays": 0,
                    "favs": 0,
                    "duration_sec": 0,
                    "channel_url": str(it.get("channel_url") or "").strip(),
                    "avatar": str(it.get("channel_avatar") or "").strip(),
                    "subscribers_text": str(it.get("channel_subscribers_text") or "").strip(),
                    "fallback_thumb": str(it.get("thumbnail") or "").strip(),
                    "sample_url": str(it.get("url") or "").strip(),
                    "platform": str(it.get("platform") or "").strip(),
                    "platform_name": str(it.get("platform_name") or "").strip(),
                    "platform_color": str(it.get("platform_color") or "").strip(),
                    "items": [],
                }
                artist_map[a_key] = ent
            else:
                if not ent.get("channel_url") and it.get("channel_url"):
                    ent["channel_url"] = str(it["channel_url"]).strip()
                if not ent.get("avatar") and it.get("channel_avatar"):
                    ent["avatar"] = str(it["channel_avatar"]).strip()
                if not ent.get("fallback_thumb") and it.get("thumbnail"):
                    ent["fallback_thumb"] = str(it["thumbnail"]).strip()
                if not ent.get("sample_url") and "youtu" in str(it.get("url") or "").lower():
                    ent["sample_url"] = str(it["url"]).strip()
            return ent

        for it in history:
            if not isinstance(it, dict):
                continue
            ent = _ensure_artist(it)
            if ent is not None:
                ent["items"].append(it)

        for it in favorites:
            if not isinstance(it, dict):
                continue
            ent = _ensure_artist(it)
            if ent is not None:
                ent["favs"] += 1
                if it not in ent["items"]:
                    ent["items"].append(it)

        for ent in artist_map.values():
            ch_url = str(ent.get("channel_url") or "").strip()
            if ch_url and (not ent.get("avatar") or not ent.get("subscribers_text")):
                prof = _peek_cached_channel_profile(ch_url)
                if prof:
                    if prof.get("avatar") and not ent.get("avatar"):
                        ent["avatar"] = prof["avatar"]
                    if prof.get("subscribers_text") and not ent.get("subscribers_text"):
                        ent["subscribers_text"] = prof["subscribers_text"]
                    if prof.get("name") and not ent.get("name"):
                        ent["name"] = prof["name"]

        # Fusión inteligente de alias multiplataforma (ej. @valenpinilla25 + Valen Pinilla)
        raw_sorted = sorted(
            artist_map.values(),
            key=lambda x: (int(x.get("plays") or 0), int(x.get("favs") or 0), int(x.get("duration_sec") or 0)),
            reverse=True,
        )
        merged_artists: list[dict] = []
        for cand in raw_sorted:
            matched_group = None
            for grp in merged_artists:
                if self._same_creator_entry(grp, cand):
                    matched_group = grp
                    break
            if matched_group is not None:
                self._merge_artist_group(matched_group, cand)
            else:
                copy_c = dict(cand)
                copy_c["aliases"] = [copy_c.get("key")]
                merged_artists.append(copy_c)

        ranked_artists = sorted(
            merged_artists,
            key=lambda x: (int(x.get("plays") or 0), int(x.get("favs") or 0), int(x.get("duration_sec") or 0)),
            reverse=True,
        )[: max(1, int(limit_artists or 8))]

        plat_entries = [v for v in stats["platform_plays"].values() if isinstance(v, dict)]
        total_plat_plays = sum(max(0, int(v.get("count") or 0)) for v in plat_entries)
        top_plat = max(plat_entries, key=lambda v: int(v.get("count") or 0)) if plat_entries else None
        top_plat_pct = int(round((int(top_plat.get("count") or 0) * 100.0) / max(1, total_plat_plays))) if top_plat else 0

        daily = stats["daily_plays"]
        today = datetime.date.today()
        plays_today = max(0, int(daily.get(today.isoformat()) or 0))
        plays_week = 0
        for d_off in range(7):
            d_key = (today - datetime.timedelta(days=d_off)).isoformat()
            try:
                plays_week += max(0, int(daily.get(d_key) or 0))
            except (TypeError, ValueError):
                pass
        streak_days = 0
        cursor = today if plays_today > 0 else (today - datetime.timedelta(days=1))
        while streak_days < 365:
            try:
                cnt = int(daily.get(cursor.isoformat()) or 0)
            except (TypeError, ValueError):
                cnt = 0
            if cnt <= 0:
                break
            streak_days += 1
            cursor -= datetime.timedelta(days=1)

        total_plays = max(int(stats["total_plays"]), len(history))
        return {
            "ranked_artists": ranked_artists,
            "total_plays": total_plays,
            "total_duration_sec": int(stats["total_listen_sec"]),
            "total_favorites": len(favorites),
            "total_subscriptions": len(subs),
            "unique_artists": len(merged_artists),
            "top_platform_name": str(top_plat.get("name") or "—") if top_plat else "—",
            "top_platform_color": str(top_plat.get("color") or "") if top_plat else "",
            "top_platform_pct": top_plat_pct,
            "plays_today": plays_today,
            "plays_week": plays_week,
            "streak_days": streak_days,
        }

    def clear_history(self, clear_stats: bool = False):
        self.data["history"] = []
        if clear_stats:
            self.data["stats"] = self._empty_stats()
        self.save()

    def save(self):
        try:
            serialized = json.dumps(self.data, ensure_ascii=False, indent=2)
            with _CACHE_LOCK:
                _atomic_write_text(LIBRARY_FILE, serialized)
        except Exception:
            pass

    @staticmethod
    def _item_key(item: dict) -> str:
        return f"{item.get('platform', '')}:{item.get('id', '')}:{item.get('url', '')}"

    def is_favorite(self, item: dict) -> bool:
        key = self._item_key(item)
        return any(self._item_key(x) == key for x in self.data["favorites"])

    def toggle_favorite(self, item: dict) -> bool:
        key = self._item_key(item)
        for i, existing in enumerate(self.data["favorites"]):
            if self._item_key(existing) == key:
                self.data["favorites"].pop(i)
                self.save()
                return False
        self.data["favorites"].insert(0, dict(item))
        self.data["favorites"] = self.data["favorites"][:200]
        self.save()
        return True

    def add_history(self, item: dict):
        if not isinstance(item, dict):
            return
        key = self._item_key(item)
        prev_entry: dict | None = None
        remaining: list[dict] = []
        for x in self.data["history"]:
            if prev_entry is None and self._item_key(x) == key:
                prev_entry = x
            else:
                remaining.append(x)

        entry = dict(item)
        if isinstance(prev_entry, dict):
            for meta_k in ("channel_url", "channel_avatar", "channel_subscribers_text"):
                if not entry.get(meta_k) and prev_entry.get(meta_k):
                    entry[meta_k] = prev_entry[meta_k]
            try:
                prev_plays = max(1, int(prev_entry.get("play_count") or 1))
            except (TypeError, ValueError):
                prev_plays = 1
            entry["play_count"] = prev_plays + 1
        else:
            entry["play_count"] = 1
        entry["played_at"] = datetime.datetime.now().isoformat(timespec="seconds")

        ch_url = str(entry.get("channel_url") or "").strip()
        if ch_url and (not entry.get("channel_avatar") or not entry.get("channel_subscribers_text")):
            prof = _peek_cached_channel_profile(ch_url)
            if prof:
                if prof.get("avatar") and not entry.get("channel_avatar"):
                    entry["channel_avatar"] = prof["avatar"]
                if prof.get("subscribers_text") and not entry.get("channel_subscribers_text"):
                    entry["channel_subscribers_text"] = prof["subscribers_text"]

        self.data["history"] = [entry] + remaining
        self.data["history"] = self.data["history"][:200]
        self._record_play_stats(entry, plays_inc=1, count_daily=True)
        self.save()

    def add_recent_query(self, query: str):
        q = query.strip()
        if not q or q.startswith(("http://", "https://")):
            return
        self.data["recent_queries"] = [x for x in self.data["recent_queries"] if x.lower() != q.lower()]
        self.data["recent_queries"].insert(0, q)
        self.data["recent_queries"] = self.data["recent_queries"][:12]
        self.save()


class _ThumbSignals(QObject):
    loaded = pyqtSignal(str, bytes, int, int)


def _thumb_download_candidates(url: str) -> list[tuple[str, bool]]:
    clean = (url or "").strip()
    if not clean:
        return []
    parsed = urllib.parse.urlparse(clean)
    host = parsed.netloc.lower()
    path = parsed.path
    if "i.ytimg.com" in host and path.startswith("/vi/"):
        parts = path.split("/")
        if len(parts) >= 4:
            vid_id = parts[2]
            fname = parts[3].lower()
            if not parsed.query and fname in ("default.jpg", "mqdefault.jpg", "hqdefault.jpg", "sddefault.jpg"):
                return [
                    (f"https://i.ytimg.com/vi/{vid_id}/maxresdefault.jpg", True),
                    (f"https://i.ytimg.com/vi/{vid_id}/hq720.jpg", True),
                    (clean, False),
                    (f"https://i.ytimg.com/vi/{vid_id}/hqdefault.jpg", False),
                    (f"https://i.ytimg.com/vi/{vid_id}/mqdefault.jpg", False),
                ]
            return [
                (clean, False),
                (f"https://i.ytimg.com/vi/{vid_id}/hqdefault.jpg", False),
                (f"https://i.ytimg.com/vi/{vid_id}/mqdefault.jpg", False),
            ]
    low = clean.lower()
    if "googleusercontent.com" in low or "ggpht.com" in low:
        upgraded = _upgrade_ytm_cover_url(clean, 544)
        if upgraded and upgraded != clean:
            return [(upgraded, True), (clean, False)]
    return [(clean, False)]


class _ThumbTask(QRunnable):
    def __init__(
        self,
        url: str,
        disk_path: Path,
        target_w: int,
        target_h: int,
        signals: _ThumbSignals,
        is_cancelled_fn,
    ):
        super().__init__()
        self.url = url
        self.disk_path = disk_path
        self.target_w = target_w
        self.target_h = target_h
        self.signals = signals
        self.is_cancelled_fn = is_cancelled_fn

    def run(self):
        if self.is_cancelled_fn():
            return
        data = b""
        try:
            if self.disk_path.is_file():
                data = self.disk_path.read_bytes()
            else:
                for cand_url, is_upgraded in _thumb_download_candidates(self.url):
                    if self.is_cancelled_fn():
                        return
                    try:
                        cand_low = cand_url.lower()
                        is_tt_cdn = any(h in cand_low for h in ("tiktokcdn", "tiktok.com", "byteimg", "ibyteimg", "tikwm"))
                        headers = {"User-Agent": HTTP_UA}
                        if is_tt_cdn:
                            headers["Referer"] = "https://www.tiktok.com/"
                        blob = b""
                        try:
                            req = urllib.request.Request(cand_url, headers=headers)
                            with urllib.request.urlopen(req, timeout=6 if is_upgraded else 8, context=get_ssl_context()) as resp:
                                blob = resp.read(4 * 1024 * 1024)
                        except Exception:
                            blob = b""
                        if (not blob) and is_tt_cdn and _has_curl_cffi():
                            from curl_cffi import requests as _cffi_req
                            r_c = _cffi_req.get(cand_url, headers=headers, impersonate="chrome", timeout=8)
                            if r_c.status_code == 200 and r_c.content:
                                blob = r_c.content[: 4 * 1024 * 1024]
                        min_bytes = 2500 if is_upgraded else 512
                        if blob and len(blob) >= min_bytes:
                            data = blob
                            break
                    except Exception:
                        continue
                if data and not self.is_cancelled_fn():
                    _atomic_write_bytes(self.disk_path, data)
                    _prune_old_files(THUMBS_DIR, MAX_THUMB_DISK_FILES)
        except Exception:
            data = b""
        if self.is_cancelled_fn():
            return
        try:
            self.signals.loaded.emit(self.url, data, self.target_w, self.target_h)
        except RuntimeError:
            pass


class ThumbnailCache(QObject):
    """Caché thread-safe de miniaturas: disco atómico + LRU en RAM sin fugas de QObject."""
    thumb_ready = pyqtSignal(str, QPixmap)

    def __init__(self, parent=None):
        super().__init__(parent)
        ensure_storage_dirs()
        self._closing = False
        self._mem: OrderedDict[str, QPixmap] = OrderedDict()
        self._inflight: set[str] = set()
        self._signals = _ThumbSignals(self)
        self._signals.loaded.connect(self._on_bytes, Qt.ConnectionType.QueuedConnection)
        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(2 if LOW_END_PC else 4)

    def _disk_path(self, url: str) -> Path:
        digest = hashlib.sha1(url.encode("utf-8")).hexdigest()
        return THUMBS_DIR / f"{digest}.img"

    def request(self, url: str, target_w: int = 640, target_h: int = 360) -> QPixmap | None:
        if self._closing or _SHUTTING_DOWN:
            return None
        clean = (url or "").strip()
        if not clean.startswith(("http://", "https://")):
            return None
        if clean in self._mem:
            self._mem.move_to_end(clean)
            return self._mem[clean]
        if clean in self._inflight:
            return None
        self._inflight.add(clean)
        if LOW_END_PC:
            cache_w = min(max(int(target_w), 320), 480)
            cache_h = min(max(int(target_h), 180), 360)
        else:
            cache_w = max(int(target_w), 640)
            cache_h = max(int(target_h), 480)
        task = _ThumbTask(
            clean,
            self._disk_path(clean),
            cache_w,
            cache_h,
            self._signals,
            lambda: self._closing or _SHUTTING_DOWN,
        )
        self._pool.start(task)
        return None

    def _on_bytes(self, url: str, raw: bytes, target_w: int, target_h: int):
        self._inflight.discard(url)
        if self._closing or _SHUTTING_DOWN or not raw:
            return
        pm = QPixmap()
        if not pm.loadFromData(raw):
            return
        if pm.width() > target_w or pm.height() > target_h:
            final_pm = pm.scaled(
                target_w,
                target_h,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
        else:
            final_pm = pm
        self._mem[url] = final_pm
        self._mem.move_to_end(url)
        while len(self._mem) > MAX_THUMB_RAM_ITEMS:
            self._mem.popitem(last=False)
        self.thumb_ready.emit(url, final_pm)

    def clear_memory(self):
        self._mem.clear()

    def shutdown(self):
        self._closing = True
        self._pool.clear()
        self._pool.waitForDone(800)
        self._inflight.clear()
        self._mem.clear()