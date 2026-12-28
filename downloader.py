import datetime
import importlib
import importlib.metadata
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tarfile
import threading
import time
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from xml.sax.saxutils import escape as xml_escape

from PyQt6.QtCore import QThread, pyqtSignal

APP_DIR = Path.home() / ".mediahub_m3"
BIN_DIR = APP_DIR / "bin"
STATE_FILE = APP_DIR / "tools_state.json"

UPDATE_INTERVAL_DAYS = 7

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    if os.name == "nt"
    else "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

FFMPEG_WIN_URL = (
    "https://github.com/yt-dlp/FFmpeg-Builds/releases/download/"
    "latest/ffmpeg-master-latest-win64-gpl.zip"
)
FFMPEG_LINUX_URL = (
    "https://github.com/yt-dlp/FFmpeg-Builds/releases/download/"
    "latest/ffmpeg-master-latest-linux64-gpl.tar.xz"
)
YTDLP_PYPI_JSON = "https://pypi.org/pypi/yt-dlp/json"


# Carga el estado persistente de herramientas desde disco
def _load_tools_state() -> dict:
    if STATE_FILE.exists():
        try:
            data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {}


# Guarda el estado persistente de herramientas en disco
def _save_tools_state(state: dict):
    try:
        APP_DIR.mkdir(parents=True, exist_ok=True)
        STATE_FILE.write_text(json.dumps(state, indent=2), encoding="utf-8")
    except Exception:
        pass


# Indica si ya paso el intervalo para volver a comprobar actualizaciones
def _is_update_check_due(state: dict, key: str) -> bool:
    raw = state.get(key)
    if not raw:
        return True
    try:
        last_dt = datetime.datetime.fromisoformat(raw)
        return (datetime.datetime.now() - last_dt).days >= UPDATE_INTERVAL_DAYS
    except Exception:
        return True


# Agrega BIN_DIR y la carpeta Scripts de Python al PATH en ejecucion
def _extend_runtime_path():
    candidates = [
        str(BIN_DIR),
        str(Path(sys.executable).parent),
        str(Path(sys.executable).parent / "Scripts"),
    ]
    current = os.environ.get("PATH", "")
    parts = [p for p in current.split(os.pathsep) if p]
    changed = False
    for path_str in candidates:
        if Path(path_str).exists() and path_str not in parts:
            parts.insert(0, path_str)
            changed = True
    if changed:
        os.environ["PATH"] = os.pathsep.join(parts)


# Ejecuta un comando sin abrir ventana de consola en Windows
def _run_silent(
    cmd: list[str],
    timeout: int = 180,
    low_priority: bool = False,
) -> subprocess.CompletedProcess:
    kwargs: dict = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
    }
    if os.name == "nt":
        flags = subprocess.CREATE_NO_WINDOW
        if low_priority:
            flags |= 0x00004000  # BELOW_NORMAL_PRIORITY_CLASS
        kwargs["creationflags"] = flags
    return subprocess.run(cmd, **kwargs)


# Convierte un string de version en tupla numerica comparable
def _parse_version(ver: str) -> tuple[int, ...]:
    nums = []
    for part in ver.replace("-", ".").split("."):
        digits = "".join(ch for ch in part if ch.isdigit())
        if digits:
            nums.append(int(digits))
        else:
            break
    return tuple(nums)


# Obtiene la version instalada de un paquete pip o None si no existe
def _get_installed_version(package_name: str) -> str | None:
    try:
        return importlib.metadata.version(package_name)
    except importlib.metadata.PackageNotFoundError:
        return None
    except Exception:
        return None


# Consulta la ultima version disponible de yt-dlp en PyPI
def _fetch_latest_ytdlp_version() -> str | None:
    try:
        req = urllib.request.Request(YTDLP_PYPI_JSON, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=6) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return data.get("info", {}).get("version")
    except Exception:
        return None


# Verifica si un binario responde correctamente al comando de version
def _verify_binary(exe_path: Path) -> bool:
    if not exe_path.exists() or exe_path.stat().st_size < 100_000:
        return False
    try:
        proc = _run_silent([str(exe_path), "-version"], timeout=10)
        return proc.returncode == 0
    except Exception:
        return False


# Devuelve la carpeta donde estan ffmpeg y ffprobe o None si faltan
def find_ffmpeg_dir() -> str | None:
    _extend_runtime_path()
    ext = ".exe" if os.name == "nt" else ""
    local_ff = BIN_DIR / f"ffmpeg{ext}"
    local_fp = BIN_DIR / f"ffprobe{ext}"
    if local_ff.exists() and local_fp.exists() and local_ff.stat().st_size > 100_000:
        return str(BIN_DIR)
    sys_ff = shutil.which("ffmpeg")
    sys_fp = shutil.which("ffprobe")
    if sys_ff and sys_fp:
        return str(Path(sys_ff).parent)
    return None


# Devuelve la carpeta real de Descargas del sistema operativo
def get_downloads_dir() -> Path:
    if os.name == "nt":
        try:
            import winreg
            sub_key = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders"
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, sub_key) as key:
                val, _ = winreg.QueryValueEx(key, "{374DE290-123F-4565-9164-39C4925E467B}")
                expanded = Path(os.path.expandvars(str(val)))
                if expanded.exists():
                    return expanded
        except Exception:
            pass
    downloads = Path.home() / "Downloads"
    downloads.mkdir(parents=True, exist_ok=True)
    return downloads


# Limpia parametros de radio o mix en URLs de YouTube
def clean_media_url(url: str) -> str:
    try:
        parsed = urllib.parse.urlparse(url.strip())
        host = parsed.netloc.lower()
        if "youtube.com" in host or "youtu.be" in host:
            qs = urllib.parse.parse_qs(parsed.query)
            if "v" in qs and qs["v"]:
                list_vals = qs.get("list", [])
                if (
                    not list_vals
                    or any(v.startswith(("RD", "UL", "WL")) for v in list_vals)
                    or "start_radio" in qs
                ):
                    clean_qs = urllib.parse.urlencode({"v": qs["v"][0]})
                    return urllib.parse.urlunparse(parsed._replace(query=clean_qs))
    except Exception:
        pass
    return url.strip()


# Formatea un peso en bytes a texto legible
def _format_size(size_bytes: int | float | None) -> str:
    if not size_bytes or size_bytes <= 0:
        return ""
    if size_bytes >= 1024 * 1024 * 1024:
        return f"{size_bytes / (1024 ** 3):.2f} GB"
    if size_bytes >= 1024 * 1024:
        return f"{size_bytes / (1024 ** 2):.1f} MB"
    if size_bytes >= 1024:
        return f"{size_bytes / 1024:.0f} KB"
    return f"{int(size_bytes)} B"


# Acorta el nombre de un codec tecnico para mostrarlo en la lista
def _short_codec(codec: str | None) -> str:
    if not codec or codec == "none":
        return ""
    low = codec.lower()
    if low.startswith("avc1"):
        return "h264"
    if low.startswith("av01"):
        return "av1"
    if low.startswith("vp09") or low.startswith("vp9"):
        return "vp9"
    if low.startswith("mp4a"):
        return "aac"
    if low.startswith("hev1") or low.startswith("hvc1"):
        return "h265"
    return low.split(".")[0]


# Valida e instala solo si falta yt-dlp, yt-dlp-ejs o deno; actualiza solo si hay version nueva
def ensure_ytdlp_stack(progress_cb=None, force_update: bool = False) -> tuple[bool, str]:
    _extend_runtime_path()
    state = _load_tools_state()

    has_ytdlp = importlib.util.find_spec("yt_dlp") is not None
    has_ejs = importlib.util.find_spec("yt_dlp_ejs") is not None
    has_deno = shutil.which("deno") is not None or importlib.util.find_spec("deno") is not None
    installed_ver = _get_installed_version("yt-dlp")

    need_install = not (has_ytdlp and has_ejs and has_deno)
    need_update = False

    if not need_install and (force_update or _is_update_check_due(state, "ytdlp_checked_at")):
        if progress_cb:
            progress_cb("Comprobando actualizaciones de yt-dlp...")
        latest = _fetch_latest_ytdlp_version()
        state["ytdlp_checked_at"] = datetime.datetime.now().isoformat()
        _save_tools_state(state)
        if latest and installed_ver and _parse_version(latest) > _parse_version(installed_ver):
            need_update = True

    if not need_install and not need_update:
        ver_label = installed_ver or "ok"
        return True, f"yt-dlp {ver_label}, EJS y Deno validados"

    if progress_cb:
        progress_cb(
            "Actualizando yt-dlp y Deno..." if need_update else "Instalando yt-dlp, EJS y Deno..."
        )

    cmd = [
        sys.executable,
        "-m",
        "pip",
        "install",
        "--upgrade",
        "--progress-bar",
        "off",
        "yt-dlp[default,deno]",
    ]
    try:
        proc = _run_silent(cmd, timeout=240)
    except Exception as exc:
        return importlib.util.find_spec("yt_dlp") is not None, f"Error al ejecutar pip: {exc}"

    importlib.invalidate_caches()
    _extend_runtime_path()
    new_ver = _get_installed_version("yt-dlp")

    if proc.returncode == 0 and importlib.util.find_spec("yt_dlp") is not None:
        state["ytdlp_checked_at"] = datetime.datetime.now().isoformat()
        state["ytdlp_version"] = new_ver or ""
        _save_tools_state(state)
        return True, f"yt-dlp {new_ver or ''} instalado y actualizado".strip()

    if importlib.util.find_spec("yt_dlp") is not None:
        return True, f"yt-dlp {new_ver or ''} disponible (actualizacion omitida)".strip()
    return False, "No se pudo instalar yt-dlp[default,deno]"


# Valida e instala windows-toasts solo en Windows cuando aun no esta instalado
def ensure_windows_toasts(progress_cb=None) -> tuple[bool, str]:
    if os.name != "nt":
        return True, "No aplica fuera de Windows"
    if importlib.util.find_spec("windows_toasts") is not None:
        return True, "windows-toasts validado"
    if progress_cb:
        progress_cb("Instalando soporte nativo de notificaciones Windows...")
    cmd = [
        sys.executable,
        "-m",
        "pip",
        "install",
        "--progress-bar",
        "off",
        "windows-toasts",
    ]
    try:
        proc = _run_silent(cmd, timeout=120)
        importlib.invalidate_caches()
        if proc.returncode == 0 and importlib.util.find_spec("windows_toasts") is not None:
            return True, "windows-toasts instalado"
    except Exception:
        pass
    return False, "Usando respaldo PowerShell WinRT"


# Obtiene la cabecera ETag o Last-Modified del archivo remoto de FFmpeg
def _fetch_remote_ffmpeg_tag(url: str) -> str:
    try:
        req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=8) as resp:
            return resp.headers.get("ETag") or resp.headers.get("Last-Modified") or ""
    except Exception:
        return ""


# Valida ffmpeg y ffprobe; solo descarga el paquete portable si faltan o si hay actualizacion forzada
def ensure_ffmpeg(progress_cb=None, force_update: bool = False) -> tuple[str | None, str]:
    state = _load_tools_state()
    found = find_ffmpeg_dir()

    if os.name == "nt":
        url = FFMPEG_WIN_URL
        archive = BIN_DIR / "_ffmpeg_tmp.zip"
    elif sys.platform.startswith("linux"):
        url = FFMPEG_LINUX_URL
        archive = BIN_DIR / "_ffmpeg_tmp.tar.xz"
    else:
        if found:
            return found, "FFmpeg del sistema validado"
        return None, "Instala FFmpeg manualmente en este sistema operativo"

    # Si ya existe y no se forza actualizacion, no se descarga de nuevo
    if found and not force_update:
        return found, "FFmpeg y FFprobe validados"

    # Si existe localmente y se pidio actualizar, comparar etiqueta remota antes de descargar
    if found and force_update and found == str(BIN_DIR):
        remote_tag = _fetch_remote_ffmpeg_tag(url)
        if remote_tag and remote_tag == state.get("ffmpeg_tag"):
            return found, "FFmpeg ya esta en su ultima version"
    elif found and force_update:
        return found, "Usando FFmpeg del sistema"

    BIN_DIR.mkdir(parents=True, exist_ok=True)
    try:
        if progress_cb:
            progress_cb("Descargando FFmpeg portable...")
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=120) as resp, open(archive, "wb") as out:
            tag = resp.headers.get("ETag") or resp.headers.get("Last-Modified") or ""
            total = int(resp.headers.get("Content-Length") or 0)
            downloaded = 0
            last_reported = -1
            while True:
                chunk = resp.read(131072)
                if not chunk:
                    break
                out.write(chunk)
                downloaded += len(chunk)
                if total > 0 and progress_cb:
                    pct = int(downloaded * 100 / total)
                    if pct != last_reported:
                        last_reported = pct
                        progress_cb(f"Instalando FFmpeg {pct}%...")

        if progress_cb:
            progress_cb("Extrayendo FFmpeg y FFprobe...")
        if os.name == "nt":
            with zipfile.ZipFile(archive, "r") as zf:
                for member in zf.namelist():
                    base = Path(member).name.lower()
                    if base in ("ffmpeg.exe", "ffprobe.exe"):
                        target = BIN_DIR / Path(member).name
                        with zf.open(member) as src, open(target, "wb") as dst:
                            shutil.copyfileobj(src, dst)
        else:
            with tarfile.open(archive, "r:xz") as tf:
                for member in tf.getmembers():
                    if not member.isfile():
                        continue
                    base = Path(member.name).name
                    if base in ("ffmpeg", "ffprobe"):
                        extracted = tf.extractfile(member)
                        if extracted:
                            target = BIN_DIR / base
                            with open(target, "wb") as dst:
                                shutil.copyfileobj(extracted, dst)
                            os.chmod(target, 0o755)

        exe_ext = ".exe" if os.name == "nt" else ""
        if _verify_binary(BIN_DIR / f"ffmpeg{exe_ext}") and _verify_binary(BIN_DIR / f"ffprobe{exe_ext}"):
            state["ffmpeg_tag"] = tag
            state["ffmpeg_checked_at"] = datetime.datetime.now().isoformat()
            _save_tools_state(state)
            _extend_runtime_path()
            return str(BIN_DIR), "FFmpeg y FFprobe instalados y validados"
    except Exception as exc:
        existing = find_ffmpeg_dir()
        if existing:
            return existing, "FFmpeg existente conservado"
        return None, f"No se pudo instalar FFmpeg: {exc}"
    finally:
        try:
            if archive.exists():
                archive.unlink()
        except Exception:
            pass

    existing = find_ffmpeg_dir()
    return existing, "FFmpeg disponible" if existing else "FFmpeg no disponible"


# Convierte un archivo de audio descargado a mp3 de 320 kbps usando FFmpeg
def _convert_file_to_mp3(src_path: Path, ffmpeg_dir: str) -> Path:
    if src_path.suffix.lower() == ".mp3":
        return src_path
    exe_name = "ffmpeg.exe" if os.name == "nt" else "ffmpeg"
    ffmpeg_exe = str(Path(ffmpeg_dir) / exe_name)
    dst_path = src_path.with_suffix(".mp3")
    counter = 1
    while dst_path.exists():
        dst_path = src_path.with_name(f"{src_path.stem} ({counter}).mp3")
        counter += 1

    cmd = [
        ffmpeg_exe,
        "-y",
        "-i",
        str(src_path),
        "-vn",
        "-codec:a",
        "libmp3lame",
        "-b:a",
        "320k",
        str(dst_path),
    ]
    try:
        proc = _run_silent(cmd, timeout=300, low_priority=True)
        if proc.returncode == 0 and dst_path.exists():
            try:
                src_path.unlink()
            except Exception:
                pass
            return dst_path
    except Exception:
        pass
    return src_path


# Construye las listas legibles de formatos de video y audio desde info_dict de yt-dlp
def _parse_available_formats(formats: list[dict], ffmpeg_ready: bool) -> tuple[list[dict], list[dict]]:
    video_items: list[tuple[tuple, dict]] = []
    audio_items: list[tuple[tuple, dict]] = []
    seen_video: set[str] = set()
    seen_audio: set[str] = set()

    for fmt in formats:
        format_id = str(fmt.get("format_id") or "").strip()
        ext = str(fmt.get("ext") or "").strip().lower()
        vcodec = str(fmt.get("vcodec") or "none").lower()
        acodec = str(fmt.get("acodec") or "none").lower()
        note = str(fmt.get("format_note") or "").lower()

        if not format_id or ext == "mhtml" or "storyboard" in note:
            continue
        if vcodec == "none" and acodec == "none":
            continue

        size_val = fmt.get("filesize") or fmt.get("filesize_approx") or 0
        size_str = _format_size(size_val)

        # Formatos de video (progresivos y adaptativos si FFmpeg esta disponible)
        if vcodec != "none":
            height = int(fmt.get("height") or 0)
            fps = int(round(fmt.get("fps") or 0))
            has_audio = acodec != "none"
            if not has_audio and not ffmpeg_ready:
                continue
            codec_lbl = _short_codec(vcodec)
            dedup_key = f"{height}-{fps}-{ext}-{codec_lbl}-{has_audio}"
            if dedup_key in seen_video and height > 0:
                continue
            seen_video.add(dedup_key)

            res = f"{height}p{fps if fps >= 50 else ''}" if height > 0 else (fmt.get("resolution") or "video")
            parts = [res, ext]
            if codec_lbl:
                parts.append(codec_lbl)
            if size_str:
                parts.append(size_str)
            parts.append("Video+Audio" if has_audio else "Video (se une audio)")
            label = " · ".join(parts)
            sort_key = (height, fps, 1 if has_audio else 0, float(fmt.get("tbr") or 0))
            video_items.append(
                (
                    sort_key,
                    {
                        "format_id": format_id,
                        "label": label,
                        "ext": ext,
                        "height": height,
                        "filesize_str": size_str,
                        "has_audio": has_audio,
                    },
                )
            )
            continue

        # Formatos solo audio
        if acodec != "none":
            abr = float(fmt.get("abr") or fmt.get("tbr") or 0)
            codec_lbl = _short_codec(acodec)
            dedup_key = f"{round(abr)}-{ext}-{codec_lbl}"
            if dedup_key in seen_audio and abr > 0:
                continue
            seen_audio.add(dedup_key)

            kbps_txt = f"{round(abr)} kbps" if abr > 0 else "audio"
            parts = [kbps_txt, ext]
            if codec_lbl and codec_lbl != ext:
                parts.append(codec_lbl)
            if size_str:
                parts.append(size_str)
            label = " · ".join(parts)
            sort_key = (abr, float(fmt.get("tbr") or 0))
            audio_items.append(
                (
                    sort_key,
                    {
                        "format_id": format_id,
                        "label": label,
                        "ext": ext,
                        "abr": abr,
                        "filesize_str": size_str,
                    },
                )
            )

    video_items.sort(key=lambda pair: pair[0], reverse=True)
    audio_items.sort(key=lambda pair: pair[0], reverse=True)
    return [item for _, item in video_items], [item for _, item in audio_items]


class DependencyCheckThread(QThread):
    """Hilo que valida y actualiza yt-dlp, Deno y FFmpeg sin reinstalar innecesariamente."""
    progress_updated = pyqtSignal(str)
    check_finished = pyqtSignal(dict)

    def __init__(self, force_update: bool = False, parent=None):
        super().__init__(parent)
        self.force_update = bool(force_update)

    # Ejecuta la validacion completa de herramientas
    def run(self):
        yt_ok, yt_msg = ensure_ytdlp_stack(self.progress_updated.emit, self.force_update)
        ff_dir, ff_msg = ensure_ffmpeg(self.progress_updated.emit, self.force_update)
        wt_ok, wt_msg = ensure_windows_toasts(self.progress_updated.emit)
        ok = yt_ok and (ff_dir is not None)
        summary = f"{yt_msg} | {ff_msg} | {wt_msg}"
        self.check_finished.emit(
            {
                "ok": ok,
                "summary": summary,
                "details": {
                    "yt_ok": yt_ok,
                    "yt_msg": yt_msg,
                    "ffmpeg_dir": ff_dir or "",
                    "ffmpeg_msg": ff_msg,
                    "wt_ok": wt_ok,
                    "wt_msg": wt_msg,
                },
            }
        )


class FormatProbeThread(QThread):
    """Hilo que valida dependencias y obtiene todos los formatos disponibles de una URL."""
    progress_updated = pyqtSignal(str)
    formats_ready = pyqtSignal(dict)

    def __init__(self, url: str, parent=None):
        super().__init__(parent)
        self.url = clean_media_url(url)

    # Consulta metadatos, miniatura y lista de formatos sin descargar el archivo
    def run(self):
        yt_ok, yt_msg = ensure_ytdlp_stack(self.progress_updated.emit, force_update=False)
        ff_dir, _ = ensure_ffmpeg(self.progress_updated.emit, force_update=False)
        ffmpeg_ready = ff_dir is not None

        if not yt_ok:
            self.formats_ready.emit(
                {
                    "ok": False,
                    "error": yt_msg,
                    "title": "",
                    "thumbnail": "",
                    "duration": 0,
                    "url": self.url,
                    "video_formats": [],
                    "audio_formats": [],
                    "ffmpeg_ready": ffmpeg_ready,
                }
            )
            return

        import yt_dlp

        self.progress_updated.emit("Leyendo todos los formatos disponibles...")
        opts: dict = {
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
            "nocolor": True,
            "skip_download": True,
        }
        if ff_dir:
            opts["ffmpeg_location"] = ff_dir
        if shutil.which("deno") is None and shutil.which("node") is not None:
            opts["js_runtimes"] = {"node": {}}

        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(self.url, download=False)
            if not info:
                raise RuntimeError("No se obtuvo informacion del medio")
            if "entries" in info and info["entries"]:
                info = info["entries"][0]

            thumbnail = info.get("thumbnail") or ""
            if not thumbnail and info.get("thumbnails"):
                thumbnail = info["thumbnails"][-1].get("url") or ""

            video_formats, audio_formats = _parse_available_formats(
                info.get("formats") or [],
                ffmpeg_ready=ffmpeg_ready,
            )
            self.formats_ready.emit(
                {
                    "ok": True,
                    "error": "",
                    "title": info.get("title") or "",
                    "thumbnail": thumbnail,
                    "duration": int(info.get("duration") or 0),
                    "url": self.url,
                    "video_formats": video_formats,
                    "audio_formats": audio_formats,
                    "ffmpeg_ready": ffmpeg_ready,
                }
            )
        except Exception as exc:
            self.formats_ready.emit(
                {
                    "ok": False,
                    "error": str(exc)[:220],
                    "title": "",
                    "thumbnail": "",
                    "duration": 0,
                    "url": self.url,
                    "video_formats": [],
                    "audio_formats": [],
                    "ffmpeg_ready": ffmpeg_ready,
                }
            )


class _DownloadCancelled(Exception):
    pass


# Limpia carpetas temporales antiguas de descargas interrumpidas
def _cleanup_stale_temp_dirs(max_age_seconds: int = 21600):
    tmp_root = APP_DIR / "tmp_downloads"
    if not tmp_root.exists():
        return
    now = time.time()
    for child in tmp_root.iterdir():
        try:
            if child.is_dir() and (now - child.stat().st_mtime) > max_age_seconds:
                shutil.rmtree(child, ignore_errors=True)
        except Exception:
            pass


# Verifica con ffprobe que el archivo descargado este integro y reproducible
def _verify_media_file(file_path: Path, ffmpeg_dir: str | None, expected_mode: str) -> tuple[bool, str]:
    if not file_path.exists() or not file_path.is_file():
        return False, "El archivo final no fue generado."
    low_name = file_path.name.lower()
    if low_name.endswith((".part", ".ytdl", ".tmp")):
        return False, "La descarga quedo inconclusa (.part)."
    if file_path.stat().st_size < 1024:
        return False, "El archivo resultante esta vacio o incompleto."

    ffprobe_exe = None
    exe_name = "ffprobe.exe" if os.name == "nt" else "ffprobe"
    if ffmpeg_dir:
        candidate = Path(ffmpeg_dir) / exe_name
        if candidate.exists():
            ffprobe_exe = str(candidate)
    if not ffprobe_exe:
        ffprobe_exe = shutil.which("ffprobe")
    if not ffprobe_exe:
        return True, ""

    cmd = [
        ffprobe_exe,
        "-v",
        "error",
        "-show_entries",
        "format=duration,format_name",
        "-show_entries",
        "stream=codec_type,codec_name",
        "-of",
        "json",
        str(file_path),
    ]
    try:
        proc = _run_silent(cmd, timeout=25)
        if proc.returncode != 0:
            return False, "El archivo multimedia fallo la verificacion de integridad."
        probe = json.loads(proc.stdout or "{}")
        streams = probe.get("streams") or []
        if not streams:
            return False, "El archivo no contiene pistas validas de audio o video."
        types = {str(s.get("codec_type") or "").lower() for s in streams}
        if expected_mode == "video" and "video" not in types:
            return False, "El archivo resultante no contiene pista de video."
        if expected_mode == "audio" and "audio" not in types:
            return False, "El archivo resultante no contiene pista de audio."
        dur_raw = (probe.get("format") or {}).get("duration")
        if dur_raw is not None:
            try:
                if float(dur_raw) <= 0.0:
                    return False, "El archivo tiene duracion invalida."
            except ValueError:
                pass
        return True, ""
    except Exception:
        return False, "No se pudo validar el contenedor multimedia."


# Localiza el archivo multimedia final dentro de la carpeta temporal de trabajo
def _resolve_job_output_file(job_dir: Path, hinted_path: str) -> Path | None:
    ignored_exts = {".part", ".ytdl", ".tmp", ".json", ".jpg", ".jpeg", ".png", ".webp"}
    if hinted_path:
        cand = Path(hinted_path)
        if cand.exists() and cand.is_file() and cand.suffix.lower() not in ignored_exts:
            return cand

    candidates: list[Path] = []
    for item in job_dir.iterdir():
        if not item.is_file():
            continue
        if item.suffix.lower() in ignored_exts:
            continue
        if item.name.endswith(".part"):
            continue
        candidates.append(item)

    if not candidates:
        return None
    candidates.sort(key=lambda p: (p.stat().st_size, p.stat().st_mtime), reverse=True)
    return candidates[0]


# Mueve de forma segura el archivo ya verificado hacia la carpeta final de Descargas
def _move_verified_to_downloads(src_path: Path, out_dir: Path) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    dest = out_dir / src_path.name
    counter = 1
    while dest.exists():
        dest = out_dir / f"{src_path.stem} ({counter}){src_path.suffix}"
        counter += 1
    shutil.move(str(src_path), str(dest))
    return dest


# Abre o resalta el archivo descargado en el Explorador de Windows
def _open_downloaded_target(filepath: str):
    if os.name != "nt":
        return
    try:
        p = Path(filepath) if filepath else None
        if p and p.exists():
            subprocess.Popen(
                ["explorer", "/select,", str(p)],
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            return
        downloads = get_downloads_dir()
        os.startfile(str(downloads))
    except Exception:
        pass


# Descarga una miniatura local temporal para mostrarla en la notificacion de Windows
def _download_toast_thumbnail(thumbnail_url: str) -> Path | None:
    if not thumbnail_url or not thumbnail_url.startswith(("http://", "https://")):
        return None
    try:
        cache_dir = APP_DIR / "toast_cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        for old in cache_dir.iterdir():
            try:
                if old.is_file() and (time.time() - old.stat().st_mtime) > 86400:
                    old.unlink()
            except Exception:
                pass

        parsed_ext = Path(urllib.parse.urlparse(thumbnail_url).path).suffix.lower()
        if parsed_ext not in (".jpg", ".jpeg", ".png", ".webp"):
            parsed_ext = ".jpg"
        dest = cache_dir / f"thumb_{int(time.time() * 1000)}{parsed_ext}"
        req = urllib.request.Request(thumbnail_url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=5) as resp, open(dest, "wb") as out:
            data = resp.read(2 * 1024 * 1024)
            if not data:
                return None
            out.write(data)
        if dest.exists() and dest.stat().st_size > 256:
            return dest
    except Exception:
        pass
    return None


# Envia una notificacion toast nativa de Windows 10 y Windows 11 mediante PowerShell WinRT
def _send_powershell_winrt_toast(title: str, message: str, thumb_path: Path | None):
    if os.name != "nt":
        return
    t_esc = xml_escape(title)
    m_esc = xml_escape(message)
    if thumb_path and thumb_path.exists():
        img_uri = xml_escape(thumb_path.resolve().as_uri())
        xml_body = (
            "<toast>"
            "<visual>"
            "<binding template='ToastImageAndText02'>"
            f"<image id='1' src='{img_uri}'/>"
            f"<text id='1'>{t_esc}</text>"
            f"<text id='2'>{m_esc}</text>"
            "</binding>"
            "</visual>"
            "</toast>"
        )
    else:
        xml_body = (
            "<toast>"
            "<visual>"
            "<binding template='ToastText02'>"
            f"<text id='1'>{t_esc}</text>"
            f"<text id='2'>{m_esc}</text>"
            "</binding>"
            "</visual>"
            "</toast>"
        )

    ps_xml = xml_body.replace("'", "''")
    ps_script = (
        "$ErrorActionPreference = 'Stop';"
        "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null;"
        "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] > $null;"
        "$xml = New-Object Windows.Data.Xml.Dom.XmlDocument;"
        f"$xml.LoadXml('{ps_xml}');"
        "$toast = New-Object Windows.UI.Notifications.ToastNotification $xml;"
        "$appId = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe';"
        "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($appId).Show($toast);"
    )
    try:
        subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", ps_script],
            capture_output=True,
            timeout=10,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    except Exception:
        pass


# Envia notificacion nativa compatible con Windows 10 y Windows 11 sin bloquear la interfaz
def send_windows_notification(
    title: str,
    message: str,
    filepath: str = "",
    thumbnail_url: str = "",
    app_name: str = "MediaHub",
):
    if os.name != "nt":
        return

    def _worker():
        thumb_path = _download_toast_thumbnail(thumbnail_url)
        try:
            from windows_toasts import Toast, ToastDisplayImage, WindowsToaster

            toaster = WindowsToaster(app_name)
            toast = Toast()
            toast.text_fields = [title, message]
            if thumb_path and thumb_path.exists():
                toast.AddImage(ToastDisplayImage.fromPath(str(thumb_path)))
            if filepath:
                toast.on_activated = lambda _, target=filepath: _open_downloaded_target(target)
            toaster.show_toast(toast)
            return
        except Exception:
            pass

        _send_powershell_winrt_toast(title, message, thumb_path)

    threading.Thread(target=_worker, daemon=True).start()


class MediaDownloadThread(QThread):
    """Hilo de descarga aislado y verificado de video o audio con soporte de formato exacto y .mp3."""
    progress_updated = pyqtSignal(int, str)
    download_finished = pyqtSignal(bool, str, str, str, str)

    def __init__(
        self,
        url: str,
        direct_url: str,
        title: str,
        mode: str,
        format_id: str,
        convert_mp3: bool,
        thumbnail_url: str,
        out_dir: Path,
        parent=None,
        notify: bool = True,
    ):
        super().__init__(parent)
        self.url = clean_media_url(url)
        self.direct_url = direct_url.strip()
        self.title = title.strip() or "media"
        self.mode = mode
        self.format_id = (format_id or "").strip()
        self.convert_mp3 = bool(convert_mp3)
        self.thumbnail_url = thumbnail_url.strip()
        self.out_dir = out_dir
        self.notify = bool(notify)
        self._last_filepath = ""
        self._cancel_requested = False

    # Permite cancelar de forma limpia sin dejar archivos corruptos en Descargas
    def request_cancel(self):
        self._cancel_requested = True

    # Recibe eventos de progreso durante la descarga de yt-dlp
    def _hook(self, d: dict):
        if self._cancel_requested or self.isInterruptionRequested():
            raise _DownloadCancelled("Descarga cancelada por el usuario.")
        status = d.get("status")
        if status == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            downloaded = d.get("downloaded_bytes") or 0
            pct = int(downloaded * 100 / total) if total > 0 else 0
            speed = d.get("speed") or 0
            speed_txt = f"{speed / (1024 * 1024):.1f} MB/s" if speed > 0 else ""
            self.progress_updated.emit(max(0, min(pct, 99)), f"Descargando {pct}% {speed_txt}".strip())
        elif status == "finished":
            filename = d.get("filename") or ""
            if filename:
                self._last_filepath = filename
            self.progress_updated.emit(99, "Uniendo y verificando archivo...")

    # Captura la ruta final tras unir pistas o convertir con FFmpeg
    def _pp_hook(self, d: dict):
        if d.get("status") == "finished":
            info = d.get("info_dict") or {}
            fp = info.get("filepath") or ""
            if fp:
                self._last_filepath = fp

    # Construye la lista ordenada de selectores de formato (selector, force_mp4)
    def _build_format_candidates(self, ffmpeg_dir: str | None) -> list[tuple[str, bool]]:
        if self.mode == "audio":
            if self.format_id and self.format_id not in ("auto_audio", "auto_best"):
                return [
                    (f"{self.format_id}/ba/best", False),
                    ("ba/b", False),
                    ("bestaudio/best", False),
                    ("best", False),
                ]
            return [("ba/b", False), ("bestaudio/best", False), ("best", False)]

        if self.format_id and self.format_id not in ("auto_best", "auto_audio"):
            if ffmpeg_dir:
                return [
                    (f"{self.format_id}+ba[ext=m4a]/{self.format_id}+ba/{self.format_id}/best", True),
                    (f"{self.format_id}+ba/{self.format_id}/best", False),
                    ("bv*[ext=mp4]+ba[ext=m4a]/bv*+ba/b", True),
                    ("bv*+ba/b", False),
                    ("best[ext=mp4]/best", False),
                ]
            return [(f"{self.format_id}/best", False), ("best[ext=mp4]/best", False), ("best", False)]

        if ffmpeg_dir:
            return [
                ("bv*[ext=mp4]+ba[ext=m4a]/bv*[ext=mp4]+ba/bv*+ba/b", True),
                ("bv*+ba/b", False),
                ("best[ext=mp4]/best", False),
                ("best", False),
            ]
        return [("best[ext=mp4]/best", False), ("best", False)]

    # Construye opciones robustas de yt-dlp en carpeta temporal aislada para evitar archivos danados
    def _build_ydl_opts(self, fmt: str, ffmpeg_dir: str | None, job_dir: Path, force_mp4: bool = True) -> dict:
        outtmpl = str(job_dir / "%(title).140s [%(id)s].%(ext)s")
        opts: dict = {
            "outtmpl": outtmpl,
            "format": fmt,
            "noplaylist": True,
            "windowsfilenames": True,
            "quiet": True,
            "no_warnings": True,
            "nocolor": True,
            "continuedl": True,
            "nopart": False,
            "skip_unavailable_fragments": False,
            "concurrent_fragment_downloads": 1,
            "retries": 10,
            "fragment_retries": 10,
            "file_access_retries": 5,
            "extractor_retries": 5,
            "socket_timeout": 30,
            "fixup": "detect_or_warn",
            "progress_hooks": [self._hook],
            "postprocessor_hooks": [self._pp_hook],
        }
        if ffmpeg_dir:
            opts["ffmpeg_location"] = ffmpeg_dir
        if shutil.which("deno") is None and shutil.which("node") is not None:
            opts["js_runtimes"] = {"node": {}}

        if self.mode == "audio":
            if self.convert_mp3 and ffmpeg_dir:
                opts["postprocessors"] = [
                    {
                        "key": "FFmpegExtractAudio",
                        "preferredcodec": "mp3",
                        "preferredquality": "320",
                    }
                ]
        elif ffmpeg_dir and force_mp4:
            opts["merge_output_format"] = "mp4"
            opts["postprocessor_args"] = {
                "merger": ["-movflags", "+faststart"],
            }

        return opts

    # Descarga directa por HTTP en carpeta temporal con verificacion antes de mover a Descargas
    def _download_direct_http(self, ffmpeg_dir: str | None, job_dir: Path) -> tuple[bool, str, str]:
        target = self.direct_url or self.url
        if not target.startswith(("http://", "https://")):
            return False, "No hay una URL directa valida para descargar.", ""
        safe_name = "".join(ch for ch in self.title if ch not in '<>:"/\\|?*').strip()[:120] or "media"
        parsed_path = urllib.parse.urlparse(target).path
        ext = Path(parsed_path).suffix
        if not ext or len(ext) > 6:
            ext = ".mp3" if self.mode == "audio" else ".mp4"
        part_dest = job_dir / f"{safe_name}{ext}.part"
        staged_dest = job_dir / f"{safe_name}{ext}"

        req = urllib.request.Request(target, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=30) as resp, open(part_dest, "wb") as out:
            total = int(resp.headers.get("Content-Length") or 0)
            read_so_far = 0
            while True:
                if self._cancel_requested or self.isInterruptionRequested():
                    raise _DownloadCancelled("Descarga cancelada por el usuario.")
                chunk = resp.read(65536)
                if not chunk:
                    break
                out.write(chunk)
                read_so_far += len(chunk)
                if total > 0:
                    pct = int(read_so_far * 100 / total)
                    self.progress_updated.emit(min(pct, 99), f"Descargando {pct}%...")
            out.flush()
            os.fsync(out.fileno())
            if total > 0 and read_so_far < total:
                return False, "La descarga HTTP directa se corto antes de completarse.", ""

        part_dest.rename(staged_dest)

        if self.mode == "audio" and self.convert_mp3 and ffmpeg_dir:
            self.progress_updated.emit(99, "Convirtiendo audio a .mp3 (320 kbps)...")
            staged_dest = _convert_file_to_mp3(staged_dest, ffmpeg_dir)

        ok_ver, err_ver = _verify_media_file(staged_dest, ffmpeg_dir, self.mode)
        if not ok_ver:
            return False, err_ver, ""

        final_dest = _move_verified_to_downloads(staged_dest, self.out_dir)
        return True, f"Guardado en Descargas: {final_dest.name}", str(final_dest)

    # Limpia todos los archivos dentro de la carpeta temporal entre reintentos
    def _clear_job_dir(self, job_dir: Path):
        for item in job_dir.iterdir():
            try:
                if item.is_dir():
                    shutil.rmtree(item, ignore_errors=True)
                else:
                    item.unlink()
            except Exception:
                pass

    # Emite resultado final y dispara notificacion nativa en Windows 10/11 si corresponde
    def _emit_result(self, ok: bool, msg: str, filepath: str):
        if self.notify:
            if ok:
                notif_title = "Descarga completada"
            elif self._cancel_requested:
                notif_title = "Descarga cancelada"
            else:
                notif_title = "Error en la descarga"
            send_windows_notification(
                title=notif_title,
                message=msg,
                filepath=filepath if ok else "",
                thumbnail_url=self.thumbnail_url,
            )
        self.download_finished.emit(ok, msg, filepath, self.mode, self.thumbnail_url)

    # Ejecuta el flujo completo de validacion, descarga aislada, verificacion y entrega
    def run(self):
        self.out_dir.mkdir(parents=True, exist_ok=True)
        _cleanup_stale_temp_dirs()
        job_dir = APP_DIR / "tmp_downloads" / f"job_{os.getpid()}_{int(time.time() * 1000)}"
        job_dir.mkdir(parents=True, exist_ok=True)

        try:
            ensure_windows_toasts(lambda msg: self.progress_updated.emit(1, msg))
            ff_dir, _ = ensure_ffmpeg(lambda msg: self.progress_updated.emit(1, msg), force_update=False)
            yt_ok, yt_msg = ensure_ytdlp_stack(lambda msg: self.progress_updated.emit(2, msg), force_update=False)

            if yt_ok:
                import yt_dlp

                candidates = self._build_format_candidates(ff_dir)
                last_err = None
                for idx, (fmt, force_mp4) in enumerate(candidates):
                    if self._cancel_requested or self.isInterruptionRequested():
                        raise _DownloadCancelled("Descarga cancelada por el usuario.")

                    msg_step = "Analizando formato elegido..." if idx == 0 else "Probando formato alternativo..."
                    self.progress_updated.emit(3, msg_step)
                    self._clear_job_dir(job_dir)
                    opts = self._build_ydl_opts(fmt, ff_dir, job_dir=job_dir, force_mp4=force_mp4)

                    try:
                        self._last_filepath = ""
                        with yt_dlp.YoutubeDL(opts) as ydl:
                            info = ydl.extract_info(self.url, download=True)
                            if not self._last_filepath and info:
                                self._last_filepath = ydl.prepare_filename(info)
                            if not self.thumbnail_url and info:
                                self.thumbnail_url = info.get("thumbnail") or ""

                        fp = _resolve_job_output_file(job_dir, self._last_filepath)
                        if fp is None:
                            raise RuntimeError("No se encontro el archivo final en la carpeta temporal.")

                        if self.mode == "audio" and self.convert_mp3:
                            mp3_candidate = fp.with_suffix(".mp3")
                            if mp3_candidate.exists():
                                fp = mp3_candidate
                            elif fp.exists() and ff_dir:
                                self.progress_updated.emit(99, "Convirtiendo audio a .mp3 (320 kbps)...")
                                fp = _convert_file_to_mp3(fp, ff_dir)

                        self.progress_updated.emit(99, "Verificando integridad del archivo...")
                        ok_ver, err_ver = _verify_media_file(fp, ff_dir, self.mode)
                        if not ok_ver:
                            raise RuntimeError(f"format verification failed: {err_ver}")

                        final_fp = _move_verified_to_downloads(fp, self.out_dir)
                        self._emit_result(
                            True,
                            f"Guardado en Descargas: {final_fp.name}",
                            str(final_fp),
                        )
                        return
                    except _DownloadCancelled:
                        raise
                    except Exception as exc:
                        last_err = exc
                        err_low = str(exc).lower()
                        if any(
                            tok in err_low
                            for tok in ("format", "merge", "ffmpeg", "requested", "verification", "postprocessing", "mux")
                        ):
                            continue
                        break

                if self.direct_url and self.direct_url.startswith(("http://", "https://")):
                    try:
                        self._clear_job_dir(job_dir)
                        self.progress_updated.emit(5, "Intentando descarga directa del flujo...")
                        ok, msg, fp = self._download_direct_http(ff_dir, job_dir)
                        if ok:
                            self._emit_result(True, msg, fp)
                            return
                    except _DownloadCancelled:
                        raise
                    except Exception:
                        pass

                err_txt = str(last_err) if last_err else "Error desconocido"
                if "drm" in err_txt.lower() or "spotify" in self.url.lower():
                    friendly = "Este contenido tiene proteccion DRM y no permite descarga directa."
                else:
                    friendly = f"No se pudo descargar de forma integra: {err_txt[:220]}"
                self._emit_result(False, friendly, "")
                return

            if self.direct_url:
                try:
                    ok, msg, fp = self._download_direct_http(ff_dir, job_dir)
                    self._emit_result(ok, msg, fp)
                    return
                except _DownloadCancelled:
                    raise
                except Exception as exc:
                    self._emit_result(False, f"Error en descarga directa: {exc}", "")
                    return

            self._emit_result(
                False,
                f"Dependencias no disponibles ({yt_msg}). Revisa tu conexion a internet.",
                "",
            )
        except _DownloadCancelled:
            self._emit_result(False, "Descarga cancelada. No se guardaron archivos danados.", "")
        finally:
            shutil.rmtree(job_dir, ignore_errors=True)