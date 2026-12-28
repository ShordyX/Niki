"""Centralized dependency manager for Niki with persistent memory.

Installs and remembers ALL external dependencies inside %APPDATA%\\niki\\bin\\:
- libVLC portable (libvlc.dll, libvlccore.dll, plugins\\) -> video playback
- FFmpeg + FFprobe (ffmpeg.exe, ffprobe.exe) -> muxing, MP3, streaming
- Deno (deno.exe) -> JavaScript runtime for yt-dlp YouTube extractors
- yt-dlp (embedded Python module or portable yt-dlp.exe fallback)
- PyAV (embedded Python fallback video engine)

Memory is persisted in %APPDATA%\\niki\\config\\tools_state.json so subsequent
launches never re-download or re-install components already present and valid.
"""

from __future__ import annotations

import datetime
import importlib
import importlib.util
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import threading
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from niki_paths import (
    BIN_DIR,
    CONFIG_DIR,
    TMP_DIR,
    TOOLS_STATE_FILE,
    VLC_PORTABLE_DIR,
    add_windows_dll_directory,
    ensure_niki_dirs,
    get_logger,
    get_ssl_context,
    is_frozen,
    prepend_env_path,
    win_silent_subprocess_kwargs,
)

HTTP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    if os.name == "nt"
    else "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_STATE_LOCK = threading.Lock()
_DEP_INSTALL_LOCK = threading.Lock()


@dataclass(frozen=True)
class DepSpec:
    key: str
    title: str
    subtitle: str
    icon: str
    accent: str
    essential: bool = True


DEPENDENCY_SPECS: tuple[DepSpec, ...] = (
    DepSpec(
        key="vlc",
        title="libVLC (Motor de video GPU)",
        subtitle="Reproducción fluida HD/4K sin codecs de Microsoft Store. Carpeta: bin\\vlc\\",
        icon="play_circle",
        accent="#FF8800",
        essential=True,
    ),
    DepSpec(
        key="ffmpeg",
        title="FFmpeg + FFprobe",
        subtitle="Conversión a MP3, unión de video+audio HD y verificación multimedia. Carpeta: bin\\",
        icon="movie",
        accent="#0B7A4B",
        essential=True,
    ),
    DepSpec(
        key="deno",
        title="Deno (Runtime JS para yt-dlp)",
        subtitle="Permite descifrar firmas modernas de YouTube para video/audio sin bloqueos. Carpeta: bin\\",
        icon="code",
        accent="#5B21B6",
        essential=True,
    ),
    DepSpec(
        key="yt_dlp",
        title="yt-dlp (Extractor y descargador)",
        subtitle="Motor principal de consulta y descarga multiplataforma (embebido o binario portable).",
        icon="download",
        accent="#1A73E8",
        essential=True,
    ),
    DepSpec(
        key="pyav",
        title="PyAV (Motor de respaldo software)",
        subtitle="Motor multimedia alternativo integrado para reproducir cuando libVLC no está activo.",
        icon="graphic_eq",
        accent="#00A896",
        essential=False,
    ),
)

DEP_SPEC_MAP: dict[str, DepSpec] = {d.key: d for d in DEPENDENCY_SPECS}


# =============================================================================
#  PERSISTENT MEMORY (%APPDATA%\niki\config\tools_state.json)
# =============================================================================

def load_tools_state() -> dict:
    with _STATE_LOCK:
        if TOOLS_STATE_FILE.is_file():
            try:
                raw = json.loads(TOOLS_STATE_FILE.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    return raw
            except Exception:
                pass
        return {}


def save_tools_state(state: dict) -> None:
    with _STATE_LOCK:
        try:
            CONFIG_DIR.mkdir(parents=True, exist_ok=True)
            tmp = TOOLS_STATE_FILE.with_name(f".{TOOLS_STATE_FILE.name}.{os.getpid()}.tmp")
            tmp.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, TOOLS_STATE_FILE)
        except Exception as exc:
            get_logger().warning("Failed to save tools_state.json: %s", exc)


def _record_tool_state(
    key: str,
    *,
    installed: bool,
    path: str = "",
    version: str = "",
    source: str = "portable",
    size_bytes: int = 0,
    error: str = "",
) -> None:
    state = load_tools_state()
    tools = state.setdefault("tools", {})
    now_iso = datetime.datetime.now().isoformat(timespec="seconds")
    tools[key] = {
        "installed": bool(installed),
        "path": str(path or ""),
        "version": str(version or ""),
        "source": str(source or ""),
        "size_bytes": int(size_bytes or 0),
        "verified_at": now_iso if installed else tools.get(key, {}).get("verified_at", ""),
        "last_error": str(error or ""),
    }
    state["bin_dir"] = str(BIN_DIR)
    state["updated_at"] = now_iso
    save_tools_state(state)


def _is_64bit() -> bool:
    return sys.maxsize > 2**32


def _exe_name(stem: str) -> str:
    return f"{stem}.exe" if os.name == "nt" else stem


def _format_size_mb(num_bytes: int) -> str:
    if num_bytes <= 0:
        return ""
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024:.0f} KB"
    return f"{num_bytes / 1048576:.1f} MB"


def _dir_size_fast(folder: Path, max_files: int = 200) -> int:
    total = 0
    seen = 0
    try:
        for p in folder.rglob("*"):
            if p.is_file():
                try:
                    total += p.stat().st_size
                except OSError:
                    pass
                seen += 1
                if seen >= max_files:
                    break
    except OSError:
        pass
    return total


# =============================================================================
#  LOCATORS (ALWAYS PRIORITIZE %APPDATA%\niki\bin\)
# =============================================================================

def is_valid_vlc_dir(path: Path) -> bool:
    if not path or not path.is_dir():
        return False
    if os.name == "nt":
        libvlc = path / "libvlc.dll"
        libcore = path / "libvlccore.dll"
        plugins = path / "plugins"
        if not (libvlc.is_file() and plugins.is_dir()):
            return False
        try:
            if libvlc.stat().st_size < 50_000:
                return False
            # Ensure libvlccore.dll exists (critical for libVLC startup on Windows)
            if libcore.is_file() and libcore.stat().st_size < 100_000:
                return False
            if not libcore.is_file():
                return False
            # Ensure plugins directory actually has modules
            has_plugin = any(plugins.rglob("*.dll"))
            return has_plugin
        except OSError:
            return False
    return True


def locate_vlc_dir(include_system: bool = True) -> tuple[Path | None, str]:
    """Locate valid libVLC directory, strictly preferring %APPDATA%\\niki\\bin\\vlc\\."""
    if is_valid_vlc_dir(VLC_PORTABLE_DIR):
        return VLC_PORTABLE_DIR, "niki_bin"

    if not include_system:
        return None, ""

    candidates: list[Path] = []
    if os.name == "nt":
        try:
            import winreg

            for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
                for sub in (r"SOFTWARE\VideoLAN\VLC", r"SOFTWARE\WOW6432Node\VideoLAN\VLC"):
                    try:
                        with winreg.OpenKey(hive, sub) as k:
                            val, _ = winreg.QueryValueEx(k, "InstallDir")
                            if val:
                                candidates.append(Path(str(val)))
                    except OSError:
                        continue
        except Exception:
            pass
        for env_key in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
            base = os.environ.get(env_key)
            if base:
                candidates.append(Path(base) / "VideoLAN" / "VLC")
        exe = shutil.which("vlc")
        if exe:
            candidates.append(Path(exe).parent)

    for cand in candidates:
        if is_valid_vlc_dir(cand):
            return cand, "system"
    return None, ""


def activate_vlc_env(vlc_dir: Path) -> None:
    """Expose a libVLC directory to python-vlc and Windows DLL loader."""
    if os.name != "nt" or not vlc_dir:
        return
    vlc_str = str(vlc_dir)
    plugins_str = str(vlc_dir / "plugins")
    os.environ["PYTHON_VLC_MODULE_PATH"] = vlc_str
    os.environ["PYTHON_VLC_LIB_PATH"] = str(vlc_dir / "libvlc.dll")
    os.environ["VLC_PLUGIN_PATH"] = plugins_str
    prepend_env_path(vlc_dir)
    add_windows_dll_directory(vlc_dir)
    if (vlc_dir / "plugins").is_dir():
        add_windows_dll_directory(vlc_dir / "plugins")


def locate_binary(stem: str, min_bytes: int = 100_000, include_system: bool = True) -> tuple[Path | None, str]:
    """Locate an executable, strictly prioritizing %APPDATA%\\niki\\bin\\."""
    local = BIN_DIR / _exe_name(stem)
    if local.is_file():
        try:
            if local.stat().st_size >= min_bytes:
                prepend_env_path(BIN_DIR)
                return local, "niki_bin"
        except OSError:
            pass
    if include_system:
        found = shutil.which(stem)
        if found:
            p = Path(found)
            try:
                if p.is_file() and p.stat().st_size >= min_bytes:
                    return p, "system"
            except OSError:
                pass
    return None, ""


def _run_version_check(exe_path: Path, arg: str = "-version", timeout: int = 8) -> tuple[bool, str]:
    kwargs: dict = {"capture_output": True, "text": True, "encoding": "utf-8", "errors": "replace", "timeout": timeout}
    kwargs.update(win_silent_subprocess_kwargs())
    try:
        proc = subprocess.run([str(exe_path), arg], **kwargs)
        if proc.returncode == 0:
            first_line = (proc.stdout or proc.stderr or "").splitlines()
            return True, (first_line[0].strip()[:80] if first_line else "")
        return False, ""
    except Exception:
        return False, ""


def _detect_vlc_version(vlc_dir: Path) -> str:
    txt = vlc_dir / "vlc-help.txt"
    readme = vlc_dir / "README.txt"
    if readme.is_file():
        try:
            head = readme.read_text(encoding="utf-8", errors="ignore")[:500]
            m = re.search(r"VLC\s+([0-9]+\.[0-9]+(?:\.[0-9]+)?)", head)
            if m:
                return m.group(1)
        except OSError:
            pass
    exe = vlc_dir / "vlc.exe"
    if exe.is_file():
        ok, line = _run_version_check(exe, "--version", timeout=5)
        if ok and line:
            return line
    if txt.is_file():
        return "portable"
    return "libVLC"


def get_dependency_status(key: str, *, fast: bool = True) -> dict:
    """Return live + remembered status dictionary for a dependency."""
    state = load_tools_state()
    mem = (state.get("tools") or {}).get(key) or {}
    spec = DEP_SPEC_MAP[key]
    info = {
        "key": key,
        "title": spec.title,
        "subtitle": spec.subtitle,
        "icon": spec.icon,
        "accent": spec.accent,
        "essential": spec.essential,
        "installed": False,
        "in_niki_dir": False,
        "path": "",
        "version": str(mem.get("version") or ""),
        "source": str(mem.get("source") or ""),
        "size_bytes": int(mem.get("size_bytes") or 0),
        "verified_at": str(mem.get("verified_at") or ""),
        "last_error": str(mem.get("last_error") or ""),
    }

    if key == "vlc":
        vdir, src = locate_vlc_dir(include_system=True)
        if vdir is not None:
            info["installed"] = True
            info["in_niki_dir"] = src == "niki_bin"
            info["path"] = str(vdir)
            info["source"] = src
            if not info["version"]:
                info["version"] = "libVLC portátil" if src == "niki_bin" else "libVLC sistema"
            if not fast:
                info["version"] = _detect_vlc_version(vdir)
                info["size_bytes"] = _dir_size_fast(vdir)
            activate_vlc_env(vdir)
        return info

    if key == "ffmpeg":
        ff, src = locate_binary("ffmpeg", min_bytes=1_000_000, include_system=True)
        fp, _ = locate_binary("ffprobe", min_bytes=500_000, include_system=True)
        if ff is not None:
            info["installed"] = True
            info["in_niki_dir"] = src == "niki_bin"
            info["path"] = str(ff.parent)
            info["source"] = src
            if not info["size_bytes"]:
                try:
                    info["size_bytes"] = ff.stat().st_size + (fp.stat().st_size if fp else 0)
                except OSError:
                    pass
            if not fast:
                ok, line = _run_version_check(ff, "-version", timeout=8)
                if ok and line:
                    info["version"] = line.split("Copyright")[0].strip()
            elif not info["version"]:
                info["version"] = "FFmpeg + FFprobe" if fp else "FFmpeg listo"
        return info

    if key == "deno":
        dn, src = locate_binary("deno", min_bytes=1_000_000, include_system=True)
        if dn is not None:
            info["installed"] = True
            info["in_niki_dir"] = src == "niki_bin"
            info["path"] = str(dn)
            info["source"] = src
            try:
                info["size_bytes"] = dn.stat().st_size
            except OSError:
                pass
            if not fast:
                ok, line = _run_version_check(dn, "--version", timeout=6)
                if ok and line:
                    info["version"] = line
            elif not info["version"]:
                info["version"] = "Deno runtime"
        return info

    if key == "yt_dlp":
        if fast and "yt_dlp" not in sys.modules:
            try:
                spec_yt = importlib.util.find_spec("yt_dlp")
            except Exception:
                spec_yt = None
            if spec_yt is not None:
                info["installed"] = True
                info["in_niki_dir"] = True
                info["path"] = "Embebido en Niki" if is_frozen() else str(Path(spec_yt.origin).parent if spec_yt.origin else "yt_dlp")
                info["source"] = "embedded"
                if not info["version"]:
                    info["version"] = "embebido"
                return info
        else:
            try:
                import yt_dlp  # noqa: F401

                ver = ""
                try:
                    from yt_dlp.version import __version__ as _yv

                    ver = str(_yv)
                except Exception:
                    ver = "embebido"
                info["installed"] = True
                info["in_niki_dir"] = True
                info["path"] = "Embebido en Niki" if is_frozen() else str(Path(yt_dlp.__file__).parent)
                info["source"] = "embedded"
                info["version"] = ver
                return info
            except Exception:
                pass
        yt_exe, src = locate_binary("yt-dlp", min_bytes=500_000, include_system=True)
        if yt_exe is not None:
            info["installed"] = True
            info["in_niki_dir"] = src == "niki_bin"
            info["path"] = str(yt_exe)
            info["source"] = src
            try:
                info["size_bytes"] = yt_exe.stat().st_size
            except OSError:
                pass
            if not fast:
                ok, line = _run_version_check(yt_exe, "--version", timeout=8)
                if ok and line:
                    info["version"] = line
        return info

    if key == "pyav":
        if fast and "av" not in sys.modules:
            try:
                spec_av = importlib.util.find_spec("av")
            except Exception:
                spec_av = None
            if spec_av is not None:
                info["installed"] = True
                info["in_niki_dir"] = True
                info["path"] = "Embebido en Niki" if is_frozen() else str(Path(spec_av.origin).parent if spec_av.origin else "av")
                info["source"] = "embedded"
                if not info["version"]:
                    info["version"] = "listo"
            return info
        try:
            import av  # noqa: F401

            info["installed"] = True
            info["in_niki_dir"] = True
            info["path"] = "Embebido en Niki" if is_frozen() else str(Path(av.__file__).parent)
            info["source"] = "embedded"
            info["version"] = str(getattr(av, "__version__", "listo"))
        except Exception:
            pass
        return info

    return info


def get_all_dependency_statuses(*, fast: bool = True) -> list[dict]:
    return [get_dependency_status(spec.key, fast=fast) for spec in DEPENDENCY_SPECS]


def count_missing_essentials() -> int:
    return sum(
        1
        for spec in DEPENDENCY_SPECS
        if spec.essential and not get_dependency_status(spec.key, fast=True)["installed"]
    )


# =============================================================================
#  SAFE STREAMED DOWNLOADS (SSL certifi + temp staging in %APPDATA%\niki\tmp)
# =============================================================================

ProgressFn = Callable[[str, int, str], None]


def _download_stream(
    url: str,
    dest: Path,
    key: str,
    label: str,
    progress_cb: ProgressFn | None = None,
    pct_start: int = 2,
    pct_end: int = 80,
    timeout: int = 45,
) -> int:
    dest.parent.mkdir(parents=True, exist_ok=True)
    req = urllib.request.Request(url, headers={"User-Agent": HTTP_UA})
    with urllib.request.urlopen(req, timeout=timeout, context=get_ssl_context()) as resp, open(dest, "wb") as out:
        total = int(resp.headers.get("Content-Length") or 0)
        read_b = 0
        last_pct = -1
        span = max(1, pct_end - pct_start)
        while True:
            chunk = resp.read(65536)
            if not chunk:
                break
            out.write(chunk)
            read_b += len(chunk)
            if progress_cb:
                if total > 0:
                    pct = pct_start + int(read_b * span / total)
                    if pct != last_pct:
                        last_pct = pct
                        progress_cb(
                            key,
                            max(pct_start, min(pct_end, pct)),
                            f"Descargando {label}: {read_b / 1048576:.1f} / {total / 1048576:.1f} MB",
                        )
                elif read_b % (512 * 1024) < 65536:
                    progress_cb(key, (pct_start + pct_end) // 2, f"Descargando {label}: {read_b / 1048576:.1f} MB...")
    return dest.stat().st_size if dest.is_file() else 0


# =============================================================================
#  INSTALLERS (PORTABLE INSIDE %APPDATA%\niki\bin\)
# =============================================================================

def install_vlc(progress_cb: ProgressFn | None = None, force: bool = False) -> tuple[bool, str]:
    ensure_niki_dirs()
    if not force and is_valid_vlc_dir(VLC_PORTABLE_DIR):
        ver = _detect_vlc_version(VLC_PORTABLE_DIR)
        activate_vlc_env(VLC_PORTABLE_DIR)
        _record_tool_state(
            "vlc",
            installed=True,
            path=str(VLC_PORTABLE_DIR),
            version=ver,
            source="niki_bin",
            size_bytes=_dir_size_fast(VLC_PORTABLE_DIR),
        )
        if progress_cb:
            progress_cb("vlc", 100, f"libVLC ya está listo en {VLC_PORTABLE_DIR}")
        return True, f"libVLC ya instalado en {VLC_PORTABLE_DIR}"

    if os.name != "nt":
        msg = "En este sistema, instala VLC desde tu gestor de paquetes."
        if progress_cb:
            progress_cb("vlc", 100, msg)
        return False, msg

    arch_dir = "win64" if _is_64bit() else "win32"
    index_urls = [
        f"https://get.videolan.org/vlc/last/{arch_dir}/",
        f"https://download.videolan.org/pub/videolan/vlc/last/{arch_dir}/",
    ]
    zip_urls: list[str] = []
    if progress_cb:
        progress_cb("vlc", 1, "Buscando la última versión estable de libVLC...")
    for idx_url in index_urls:
        try:
            req = urllib.request.Request(idx_url, headers={"User-Agent": HTTP_UA})
            with urllib.request.urlopen(req, timeout=15, context=get_ssl_context()) as resp:
                html = resp.read().decode("utf-8", errors="replace")
            matches = re.findall(rf'href="(vlc-[0-9.]+-{arch_dir}\.zip)"', html)
            if matches:
                zip_urls.append(idx_url + matches[-1])
                break
        except Exception:
            continue
    # Known stable fallbacks
    zip_urls.extend(
        [
            f"https://get.videolan.org/vlc/3.0.21/{arch_dir}/vlc-3.0.21-{arch_dir}.zip",
            f"https://download.videolan.org/pub/videolan/vlc/3.0.21/{arch_dir}/vlc-3.0.21-{arch_dir}.zip",
        ]
    )

    archive_path = TMP_DIR / f"_niki_vlc_{arch_dir}.zip"
    staging_dir = TMP_DIR / f"_niki_vlc_stage_{os.getpid()}"
    last_err = "No se pudo descargar el archivo de libVLC."
    try:
        downloaded = False
        for z_url in zip_urls:
            try:
                if archive_path.exists():
                    archive_path.unlink(missing_ok=True)
                _download_stream(z_url, archive_path, "vlc", "libVLC portátil", progress_cb, 3, 76, timeout=60)
                if archive_path.is_file() and archive_path.stat().st_size > 10_000_000 and zipfile.is_zipfile(archive_path):
                    downloaded = True
                    break
                last_err = "El paquete descargado de libVLC no es un ZIP válido."
            except Exception as exc:
                last_err = str(exc)[:180]
                continue

        if not downloaded:
            _record_tool_state("vlc", installed=False, error=last_err)
            return False, f"Error descargando libVLC: {last_err}"

        if progress_cb:
            progress_cb("vlc", 78, "Extrayendo libVLC y plugins en %APPDATA%\\niki\\bin\\vlc\\...")

        if staging_dir.exists():
            shutil.rmtree(staging_dir, ignore_errors=True)
        staging_dir.mkdir(parents=True, exist_ok=True)

        with zipfile.ZipFile(archive_path, "r") as zf:
            members = [m for m in zf.infolist() if not m.is_dir()]
            total_m = max(1, len(members))
            for i, member in enumerate(members):
                parts = Path(member.filename).parts
                if len(parts) <= 1:
                    continue
                rel = Path(*parts[1:])
                dest = staging_dir / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(member, "r") as src, open(dest, "wb") as dst:
                    shutil.copyfileobj(src, dst, length=65536)
                if progress_cb and i % 40 == 0:
                    progress_cb("vlc", 78 + int(i * 18 / total_m), "Extrayendo plugins de libVLC...")

        if not is_valid_vlc_dir(staging_dir):
            last_err = "libVLC extraído está incompleto (faltan libvlc.dll, libvlccore.dll o plugins)."
            _record_tool_state("vlc", installed=False, error=last_err)
            return False, last_err

        # Replace target atomically if possible
        if VLC_PORTABLE_DIR.exists():
            backup_dir = TMP_DIR / f"_niki_vlc_old_{os.getpid()}"
            if backup_dir.exists():
                shutil.rmtree(backup_dir, ignore_errors=True)
            try:
                shutil.move(str(VLC_PORTABLE_DIR), str(backup_dir))
                shutil.move(str(staging_dir), str(VLC_PORTABLE_DIR))
                shutil.rmtree(backup_dir, ignore_errors=True)
            except Exception:
                # Fallback copy-over if a DLL is locked
                shutil.copytree(str(staging_dir), str(VLC_PORTABLE_DIR), dirs_exist_ok=True)
                shutil.rmtree(staging_dir, ignore_errors=True)
        else:
            VLC_PORTABLE_DIR.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(staging_dir), str(VLC_PORTABLE_DIR))

        activate_vlc_env(VLC_PORTABLE_DIR)
        ver = _detect_vlc_version(VLC_PORTABLE_DIR)
        sz = _dir_size_fast(VLC_PORTABLE_DIR)
        _record_tool_state(
            "vlc",
            installed=True,
            path=str(VLC_PORTABLE_DIR),
            version=ver,
            source="niki_bin",
            size_bytes=sz,
        )
        if progress_cb:
            progress_cb("vlc", 100, f"libVLC listo en {VLC_PORTABLE_DIR}")
        return True, f"libVLC ({ver}) instalado en {VLC_PORTABLE_DIR}"
    except Exception as exc:
        err = str(exc)[:180]
        _record_tool_state("vlc", installed=False, error=err)
        return False, f"Error instalando libVLC: {err}"
    finally:
        try:
            archive_path.unlink(missing_ok=True)
        except OSError:
            pass
        if staging_dir.exists():
            shutil.rmtree(staging_dir, ignore_errors=True)


def install_ffmpeg(progress_cb: ProgressFn | None = None, force: bool = False) -> tuple[bool, str]:
    ensure_niki_dirs()
    local_ff = BIN_DIR / _exe_name("ffmpeg")
    local_fp = BIN_DIR / _exe_name("ffprobe")
    if not force and local_ff.is_file() and local_ff.stat().st_size > 1_000_000 and local_fp.is_file():
        ok, line = _run_version_check(local_ff, "-version", timeout=8)
        if ok:
            ver = line.split("Copyright")[0].strip() if line else "FFmpeg + FFprobe"
            prepend_env_path(BIN_DIR)
            _record_tool_state(
                "ffmpeg",
                installed=True,
                path=str(BIN_DIR),
                version=ver,
                source="niki_bin",
                size_bytes=local_ff.stat().st_size + local_fp.stat().st_size,
            )
            if progress_cb:
                progress_cb("ffmpeg", 100, f"FFmpeg + FFprobe ya listos en {BIN_DIR}")
            return True, f"FFmpeg + FFprobe ya instalados en {BIN_DIR}"

    if os.name == "nt":
        if _is_64bit():
            urls = [
                ("yt-dlp/FFmpeg-Builds (win64)", "https://github.com/yt-dlp/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win64-gpl.zip"),
                ("gyan.dev (essentials)", "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip"),
            ]
        else:
            urls = [
                ("yt-dlp/FFmpeg-Builds (win32)", "https://github.com/yt-dlp/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win32-gpl.zip"),
            ]
    else:
        urls = [
            ("yt-dlp/FFmpeg-Builds (linux64)", "https://github.com/yt-dlp/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-linux64-gpl.tar.xz"),
        ]

    targets = {_exe_name("ffmpeg").lower(), _exe_name("ffprobe").lower()}
    last_err = "No se pudo descargar FFmpeg."
    for label, url in urls:
        suffix = ".zip" if url.lower().endswith(".zip") else ".tar.xz"
        archive_path = TMP_DIR / f"_niki_ffmpeg{suffix}"
        try:
            _download_stream(url, archive_path, "ffmpeg", f"FFmpeg ({label})", progress_cb, 3, 82, timeout=60)
            if progress_cb:
                progress_cb("ffmpeg", 85, "Extrayendo ffmpeg y ffprobe en %APPDATA%\\niki\\bin\\...")
            got_ff = False
            if suffix == ".zip":
                with zipfile.ZipFile(archive_path, "r") as zf:
                    for member in zf.infolist():
                        if member.is_dir():
                            continue
                        base = Path(member.filename).name.lower()
                        if base in targets:
                            out_file = BIN_DIR / (_exe_name("ffmpeg") if base == _exe_name("ffmpeg").lower() else _exe_name("ffprobe"))
                            tmp_out = out_file.with_suffix(out_file.suffix + ".tmp")
                            with zf.open(member, "r") as src, open(tmp_out, "wb") as dst:
                                shutil.copyfileobj(src, dst, length=65536)
                            os.replace(tmp_out, out_file)
                            if base == _exe_name("ffmpeg").lower():
                                got_ff = True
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
                            out_file = BIN_DIR / (_exe_name("ffmpeg") if base == _exe_name("ffmpeg").lower() else _exe_name("ffprobe"))
                            tmp_out = out_file.with_suffix(out_file.suffix + ".tmp")
                            with src, open(tmp_out, "wb") as dst:
                                shutil.copyfileobj(src, dst, length=65536)
                            os.chmod(tmp_out, 0o755)
                            os.replace(tmp_out, out_file)
                            if base == _exe_name("ffmpeg").lower():
                                got_ff = True

            if got_ff and local_ff.is_file():
                ok, line = _run_version_check(local_ff, "-version", timeout=10)
                if ok:
                    ver = line.split("Copyright")[0].strip() if line else "FFmpeg + FFprobe"
                    prepend_env_path(BIN_DIR)
                    sz = local_ff.stat().st_size + (local_fp.stat().st_size if local_fp.is_file() else 0)
                    _record_tool_state("ffmpeg", installed=True, path=str(BIN_DIR), version=ver, source="niki_bin", size_bytes=sz)
                    if progress_cb:
                        progress_cb("ffmpeg", 100, f"FFmpeg + FFprobe listos en {BIN_DIR}")
                    return True, f"FFmpeg + FFprobe instalados en {BIN_DIR}"
        except Exception as exc:
            last_err = str(exc)[:180]
        finally:
            try:
                archive_path.unlink(missing_ok=True)
            except OSError:
                pass

    # Fallback: bundled imageio_ffmpeg if available (gives ffmpeg.exe even offline)
    try:
        import imageio_ffmpeg

        bundled = Path(imageio_ffmpeg.get_ffmpeg_exe())
        if bundled.is_file():
            shutil.copy2(bundled, local_ff)
            if os.name != "nt":
                os.chmod(local_ff, 0o755)
            ok, line = _run_version_check(local_ff, "-version", timeout=10)
            if ok:
                ver = line.split("Copyright")[0].strip() if line else "FFmpeg (respaldo)"
                prepend_env_path(BIN_DIR)
                _record_tool_state("ffmpeg", installed=True, path=str(BIN_DIR), version=ver, source="niki_bin", size_bytes=local_ff.stat().st_size)
                if progress_cb:
                    progress_cb("ffmpeg", 100, f"FFmpeg respaldo listo en {BIN_DIR}")
                return True, f"FFmpeg respaldo instalado en {BIN_DIR}"
    except Exception:
        pass

    _record_tool_state("ffmpeg", installed=False, error=last_err)
    return False, f"Error instalando FFmpeg: {last_err}"


def install_deno(progress_cb: ProgressFn | None = None, force: bool = False) -> tuple[bool, str]:
    ensure_niki_dirs()
    local_deno = BIN_DIR / _exe_name("deno")
    if not force and local_deno.is_file() and local_deno.stat().st_size > 1_000_000:
        ok, line = _run_version_check(local_deno, "--version", timeout=6)
        if ok:
            prepend_env_path(BIN_DIR)
            _record_tool_state("deno", installed=True, path=str(local_deno), version=line, source="niki_bin", size_bytes=local_deno.stat().st_size)
            if progress_cb:
                progress_cb("deno", 100, f"Deno ya instalado en {local_deno}")
            return True, f"Deno ya listo en {local_deno}"

    if os.name == "nt":
        if not _is_64bit():
            msg = "Deno oficial requiere Windows de 64 bits."
            _record_tool_state("deno", installed=False, error=msg)
            return False, msg
        url = "https://github.com/denoland/deno/releases/latest/download/deno-x86_64-pc-windows-msvc.zip"
    else:
        url = "https://github.com/denoland/deno/releases/latest/download/deno-x86_64-unknown-linux-gnu.zip"

    archive_path = TMP_DIR / "_niki_deno.zip"
    try:
        _download_stream(url, archive_path, "deno", "Deno runtime", progress_cb, 3, 82, timeout=60)
        if progress_cb:
            progress_cb("deno", 86, "Extrayendo deno.exe en %APPDATA%\\niki\\bin\\...")
        with zipfile.ZipFile(archive_path, "r") as zf:
            for member in zf.infolist():
                if not member.is_dir() and Path(member.filename).name.lower() == _exe_name("deno").lower():
                    tmp_out = local_deno.with_suffix(local_deno.suffix + ".tmp")
                    with zf.open(member, "r") as src, open(tmp_out, "wb") as dst:
                        shutil.copyfileobj(src, dst, length=65536)
                    if os.name != "nt":
                        os.chmod(tmp_out, 0o755)
                    os.replace(tmp_out, local_deno)
                    break
        if local_deno.is_file():
            ok, line = _run_version_check(local_deno, "--version", timeout=8)
            if ok:
                prepend_env_path(BIN_DIR)
                _record_tool_state("deno", installed=True, path=str(local_deno), version=line, source="niki_bin", size_bytes=local_deno.stat().st_size)
                if progress_cb:
                    progress_cb("deno", 100, f"Deno listo en {local_deno}")
                return True, f"Deno instalado en {local_deno}"
        err = "No se encontró deno.exe válido tras extraer."
        _record_tool_state("deno", installed=False, error=err)
        return False, err
    except Exception as exc:
        err = str(exc)[:180]
        _record_tool_state("deno", installed=False, error=err)
        return False, f"Error instalando Deno: {err}"
    finally:
        try:
            archive_path.unlink(missing_ok=True)
        except OSError:
            pass


def install_yt_dlp(progress_cb: ProgressFn | None = None, force: bool = False) -> tuple[bool, str]:
    ensure_niki_dirs()
    if not force:
        st = get_dependency_status("yt_dlp", fast=True)
        if st["installed"]:
            _record_tool_state("yt_dlp", installed=True, path=st["path"], version=st["version"], source=st["source"], size_bytes=st["size_bytes"])
            if progress_cb:
                progress_cb("yt_dlp", 100, f"yt-dlp ya disponible ({st['version']})")
            return True, f"yt-dlp ya listo ({st['version']})"

    # Prefer portable yt-dlp.exe inside %APPDATA%\niki\bin\ when frozen or forced
    if os.name == "nt":
        local_exe = BIN_DIR / "yt-dlp.exe"
        tmp_exe = TMP_DIR / f"_niki_yt-dlp_{os.getpid()}.exe.tmp"
        url = "https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp.exe"
        try:
            if tmp_exe.exists():
                tmp_exe.unlink(missing_ok=True)
            _download_stream(url, tmp_exe, "yt_dlp", "yt-dlp portátil", progress_cb, 5, 92, timeout=60)
            ok, ver = _run_version_check(tmp_exe, "--version", timeout=10)
            if ok:
                os.replace(tmp_exe, local_exe)
                prepend_env_path(BIN_DIR)
                _record_tool_state("yt_dlp", installed=True, path=str(local_exe), version=ver, source="niki_bin", size_bytes=local_exe.stat().st_size)
                if progress_cb:
                    progress_cb("yt_dlp", 100, f"yt-dlp portátil ({ver}) listo")
                return True, f"yt-dlp portátil ({ver}) instalado en {local_exe}"
            raise RuntimeError("El binario descargado de yt-dlp no respondió correctamente.")
        except Exception as exc:
            err = str(exc)[:180]
            try:
                tmp_exe.unlink(missing_ok=True)
            except OSError:
                pass
            if not is_frozen():
                pass
            else:
                _record_tool_state("yt_dlp", installed=False, error=err)
                return False, f"Error descargando yt-dlp: {err}"

    if not is_frozen():
        try:
            if progress_cb:
                progress_cb("yt_dlp", 40, "Instalando/actualizando yt-dlp en Python...")
            cmd = [sys.executable, "-m", "pip", "install", "--upgrade", "--progress-bar", "off", "yt-dlp"]
            kwargs: dict = {"capture_output": True, "text": True}
            kwargs.update(win_silent_subprocess_kwargs())
            proc = subprocess.run(cmd, **kwargs)
            if proc.returncode == 0:
                importlib.invalidate_caches()
                st = get_dependency_status("yt_dlp", fast=True)
                _record_tool_state("yt_dlp", installed=True, path=st["path"], version=st["version"], source="embedded")
                if progress_cb:
                    progress_cb("yt_dlp", 100, f"yt-dlp ({st['version']}) listo")
                return True, f"yt-dlp ({st['version']}) listo"
        except Exception as exc:
            _record_tool_state("yt_dlp", installed=False, error=str(exc)[:180])
            return False, str(exc)[:180]

    return False, "No se pudo instalar yt-dlp."


def install_pyav(progress_cb: ProgressFn | None = None, force: bool = False) -> tuple[bool, str]:
    try:
        import av  # noqa: F401

        ver = str(getattr(av, "__version__", "listo"))
        _record_tool_state("pyav", installed=True, path="Embebido en Niki" if is_frozen() else str(Path(av.__file__).parent), version=ver, source="embedded")
        if progress_cb:
            progress_cb("pyav", 100, f"PyAV ({ver}) ya está disponible")
        return True, f"PyAV ({ver}) listo"
    except ImportError:
        if is_frozen():
            msg = "PyAV debe ir embebido en Niki.exe (recompila con niki.spec)."
            _record_tool_state("pyav", installed=False, error=msg)
            return False, msg
        if progress_cb:
            progress_cb("pyav", 35, "Instalando PyAV...")
        cmd = [sys.executable, "-m", "pip", "install", "--upgrade", "--progress-bar", "off", "av"]
        kwargs: dict = {"capture_output": True, "text": True}
        kwargs.update(win_silent_subprocess_kwargs())
        proc = subprocess.run(cmd, **kwargs)
        if proc.returncode == 0:
            importlib.invalidate_caches()
            try:
                import av  # noqa: F401

                ver = str(getattr(av, "__version__", "listo"))
                _record_tool_state("pyav", installed=True, path=str(Path(av.__file__).parent), version=ver, source="embedded")
                if progress_cb:
                    progress_cb("pyav", 100, f"PyAV ({ver}) instalado")
                return True, f"PyAV ({ver}) instalado"
            except ImportError:
                pass
        msg = "No se pudo instalar PyAV."
        _record_tool_state("pyav", installed=False, error=msg)
        return False, msg


_INSTALLERS: dict[str, Callable[..., tuple[bool, str]]] = {
    "vlc": install_vlc,
    "ffmpeg": install_ffmpeg,
    "deno": install_deno,
    "yt_dlp": install_yt_dlp,
    "pyav": install_pyav,
}


def install_dependency(key: str, progress_cb: ProgressFn | None = None, force: bool = False) -> tuple[bool, str]:
    fn = _INSTALLERS.get(key)
    if fn is None:
        return False, f"Dependencia desconocida: {key}"
    with _DEP_INSTALL_LOCK:
        return fn(progress_cb=progress_cb, force=force)


def install_all_dependencies(progress_cb: ProgressFn | None = None, force: bool = False) -> dict[str, tuple[bool, str]]:
    """Install all missing (or all if force=True) dependencies into %APPDATA%\\niki\\bin\\."""
    results: dict[str, tuple[bool, str]] = {}
    with _DEP_INSTALL_LOCK:
        for spec in DEPENDENCY_SPECS:
            fn = _INSTALLERS[spec.key]
            results[spec.key] = fn(progress_cb=progress_cb, force=force)
    return results


def sync_memory_on_startup() -> None:
    """Fast local-only scan to keep tools_state.json accurate without downloading."""
    ensure_niki_dirs()
    prepend_env_path(BIN_DIR)
    state = load_tools_state()
    tools = state.setdefault("tools", {})
    now_iso = datetime.datetime.now().isoformat(timespec="seconds")
    changed = False
    for spec in DEPENDENCY_SPECS:
        st = get_dependency_status(spec.key, fast=True)
        if st["installed"]:
            prev = tools.get(spec.key) or {}
            new_entry = {
                "installed": True,
                "path": str(st["path"] or ""),
                "version": str(st["version"] or ""),
                "source": str(st["source"] or ""),
                "size_bytes": int(st["size_bytes"] or 0),
                "verified_at": now_iso,
                "last_error": "",
            }
            if (
                prev.get("installed") != True
                or prev.get("path") != new_entry["path"]
                or prev.get("version") != new_entry["version"]
                or prev.get("source") != new_entry["source"]
                or prev.get("size_bytes") != new_entry["size_bytes"]
            ):
                tools[spec.key] = new_entry
                changed = True
    if changed:
        state["bin_dir"] = str(BIN_DIR)
        state["updated_at"] = now_iso
        save_tools_state(state)
