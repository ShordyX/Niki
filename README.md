<p align="center">
  <img src="images/niki-logo.png" alt="Logo de Niki" width="160">
</p>

<h1 align="center">Niki</h1>

<p align="center">
  Reproductor multimedia y gestor de descargas para Windows, desarrollado en Python y PyQt6.<br>
  Sin navegador embebido, sin anuncios y sin dependencias de Microsoft Store.
</p>

<p align="center">
  <img src="https://img.shields.io/badge/Python-3.10%2B-3776AB?style=flat-square&logo=python&logoColor=white" alt="Python">
  <img src="https://img.shields.io/badge/PyQt6-Interfaz%20nativa-41CD52?style=flat-square&logo=qt&logoColor=white" alt="PyQt6">
  <img src="https://img.shields.io/badge/libVLC-Video%20GPU-FF8800?style=flat-square&logo=vlcmediaplayer&logoColor=white" alt="libVLC">
  <img src="https://img.shields.io/badge/FFmpeg-Audio%20y%20Video-007808?style=flat-square&logo=ffmpeg&logoColor=white" alt="FFmpeg">
  <img src="https://img.shields.io/badge/yt--dlp-Extractor-D93025?style=flat-square" alt="yt-dlp">
  <img src="https://img.shields.io/badge/Deno-Runtime%20JS-111827?style=flat-square&logo=deno&logoColor=white" alt="Deno">
  <img src="https://img.shields.io/badge/PyAV-Respaldo-00A896?style=flat-square" alt="PyAV">
  <img src="https://img.shields.io/badge/PyInstaller-Portable%20x64-5B21B6?style=flat-square" alt="PyInstaller">
  <img src="https://img.shields.io/badge/Windows-10%20%7C%2011%20%7C%20LTSC-0078D4?style=flat-square&logo=windows&logoColor=white" alt="Windows">
</p>

<p align="center">
  <a href="#descarga-y-prueba-rapida">Descargar Niki.exe</a> ·
  <a href="#recorrido-por-la-interfaz">Interfaz</a> ·
  <a href="#como-funciona-por-dentro">Arquitectura</a> ·
  <a href="#requisitos-del-sistema">Requisitos</a> ·
  <a href="#seguridad-y-privacidad">Seguridad</a> ·
  <a href="#compilar-desde-el-codigo-fuente">Compilar</a>
</p>

---

## Que es Niki

Niki es una aplicacion de escritorio nativa para Windows 10, Windows 11 y sus ediciones LTSC. Centraliza la busqueda, reproduccion y descarga de musica y video desde multiples plataformas publicas mediante JSON y extractores locales, sin depender de Chromium, Electron ni WebView.

Toda la configuracion, el historial, la cache, los registros y los binarios externos que descarga la propia aplicacion se guardan en una unica carpeta del perfil del usuario: `%APPDATA%\niki\`.

---

## Descarga y prueba rapida

No es necesario instalar Python ni realizar ninguna configuracion previa para probar la aplicacion.

1. Abre la seccion **Releases** del repositorio en GitHub.
2. Descarga `Niki.exe` de la ultima version publicada.
3. Ejecutalo directamente desde cualquier carpeta.
4. En el primer arranque, si deseas reproduccion de video acelerada por GPU y conversion a MP3, entra a **Depend.** en la barra lateral y pulsa **Instalar faltantes**.

| Dato | Valor de la compilacion actual |
| :--- | :--- |
| Archivo | `Niki.exe` |
| Version | `1.0.0.0` |
| Tamano aproximado | `149.25 MB` (`156,501,570` bytes) |
| Arquitectura | Windows x64 |
| Privilegios requeridos | Usuario estandar (`asInvoker`) |
| SHA-256 | `C2ACE1A67E42141B122DAF6509F21A98033407667BB23757297D67565B2DEC8E` |

Para comprobar que el archivo descargado coincide con el binario compilado, ejecuta en PowerShell:

```powershell
Get-FileHash .\Niki.exe -Algorithm SHA256
```

---

## Recorrido por la interfaz

### Inicio (tema claro y tema oscuro)

La pantalla principal funciona como panel de entrada a la biblioteca local. Muestra el saludo, la fecha y hora, la ultima pista reproducida para retomarla en un clic, un resumen del artista mas escuchado, mixes generados a partir del historial y logros de uso local. Desde la parte superior se accede a la busqueda global, al selector de plataforma, al inspector JSON y a la carpeta de descargas.

<p align="center">
  <img src="images/01-inicio.png" alt="Pantalla de Inicio en modo claro" width="860">
</p>

<p align="center">
  <img src="images/07-inicio-oscuro.png" alt="Pantalla de Inicio en modo oscuro" width="860">
</p>

### Menu de redes y fuentes

El boton **Redes** abre el listado de plataformas disponibles e indica con una marca la fuente activa. Al final del menu permite registrar cualquier API JSON externa o archivo `.json` local para consultar catalogos propios.

<p align="center">
  <img src="images/08-redes-menu.png" alt="Menu lateral de redes y fuentes JSON" width="220">
</p>

### Instalar dependencias

Este apartado descarga, valida y recuerda todo lo que Niki necesita fuera del ejecutable dentro de `%APPDATA%\niki\bin\`. Cada arranque comprueba el registro local (`tools_state.json`) y la integridad basica en disco; si un componente ya esta listo, no vuelve a descargarlo.

Desde esta vista se pueden instalar solo los elementos faltantes, reparar o reinstalar todo, forzar una verificacion de estado o abrir directamente la carpeta `bin\`.

<p align="center">
  <img src="images/02-dependencias.png" alt="Seccion Instalar dependencias" width="860">
</p>

### Descargas

Muestra los archivos guardados en las carpetas estandar del sistema (`Musica\Niki` y `Videos\Niki`), con filtros por tipo (`Todo`, `Musica`, `Videos`), formato, tamano y fecha. Cada fila permite reproducir dentro de Niki, abrir con el reproductor del sistema, localizar el archivo en el Explorador o eliminarlo.

<p align="center">
  <img src="images/03-descargas.png" alt="Seccion Descargas" width="860">
</p>

### Favoritos e historial

Ambas vistas leen directamente el indice local en `%APPDATA%\niki\data\library.json`. Desde las tarjetas se puede reproducir, descargar, alternar favorito o volver a lanzar busquedas recientes con los chips superiores.

<p align="center">
  <img src="images/04-favoritos.png" alt="Seccion Favoritos" width="860">
</p>

<p align="center">
  <img src="images/05-historial.png" alt="Seccion Historial reciente" width="860">
</p>

### Reproductor

Combina escenario de video o audio nativo (sin bordes ni controles del navegador), ficha del canal con descripcion y enlaces navegables, seccion de comentarios y panel lateral con **Cola** y **Relacionados**. En ventanas estrechas (hasta `640x480`) el panel lateral se apila debajo para mantener el reproductor y los controles visibles.

<p align="center">
  <img src="images/06-reproductor.png" alt="Vista del reproductor" width="860">
</p>

### Ajustes y personalizacion

Permite alternar entre modo claro y oscuro, elegir entre cinco acentos de color (`Azul Google`, `Lavanda Pixel`, `Esmeralda`, `Coral calido`, `BLACKPINK`), fijar la calidad de reproduccion predeterminada, limitar resultados por busqueda, seleccionar el motor de video, probar el aviso sonoro MIDI al completar descargas, limpiar la cache y abrir directamente el gestor de dependencias.

<p align="center">
  <img src="images/09-ajustes.png" alt="Ventana de Ajustes" width="460">
</p>

---

## Como funciona por dentro

### Arquitectura modular

| Archivo | Funcion principal |
| :--- | :--- |
| `main.py` | Interfaz PyQt6, navegacion lateral, pantalla de inicio, reproductor, cola, comentarios, notificaciones flotantes y dialogos. |
| `media_network.py` | Busquedas multiplataforma, resolucion de streams y calidades, perfiles de canal, cache en disco y en RAM, y biblioteca local. |
| `niki_deps.py` | Instalacion, verificacion y memoria persistente (`tools_state.json`) de `libVLC`, `FFmpeg`, `FFprobe`, `Deno`, `yt-dlp` y `PyAV`. |
| `niki_paths.py` | Rutas centralizadas en `%APPDATA%\niki\`, migracion desde `~/.mediahub_m3`, logs rotativos, SSL con `certifi` y subprocesos sin consola. |
| `generate_niki_icon.py` | Generador programatico de icono multi-resolucion en formato `.png` y `.ico`. |
| `niki.spec` / `build_niki.py` | Configuracion y script reproducible de compilacion con PyInstaller en un solo ejecutable. |
| `verify_niki.py` | Validacion sintactica, estructura de `%APPDATA%\niki\` y prueba de interfaz en multiples resoluciones. |

### Fuentes y plataformas soportadas

| Plataforma | Categoria | Descripcion |
| :--- | :--- | :--- |
| YouTube Music | Musica | Canciones, albumes y audios oficiales via JSON. |
| YouTube | Video | Videos, directos, covers y podcasts sin navegador. |
| Deezer API | Musica | API JSON publica con portadas HD y audio. |
| SoundCloud | Musica | Pistas independientes, remixes y creadores. |
| iTunes / Apple | Musica | Catalogo JSON con portadas de alta resolucion. |
| Dailymotion | Video | Videos publicos HD, noticias y canales. |
| Radio en Vivo | Musica | Emisoras internacionales en directo. |
| Audius Music | Musica | Musica independiente completa. |
| Mixcloud | Musica | DJ sets, mezclas largas y programas de radio. |
| Internet Archive | Video | Conciertos, peliculas y audio de dominio publico. |
| PeerTube (Sepia) | Video | Red federada abierta de video. |
| Apple Podcasts | Musica | Episodios completos en audio directo. |
| TikTok | Video | Videos cortos y creadores. |
| Fuente JSON personalizada | Musica o Video | Cualquier endpoint HTTP con `{q}` o archivo `.json` local. |

### Motores de reproduccion

| Motor | Tecnologia | Cuando se usa |
| :--- | :--- | :--- |
| `vlc` (por defecto en modo automatico) | `libVLC` + `python-vlc` | Reproduccion de video HD/4K acelerada por GPU sin depender de codecs propietarios de Windows. |
| `pyav` | PyAV (`av`) + `QAudioSink` | Respaldo integrado por software incluido dentro de `Niki.exe`. |
| `qt_ffmpeg` / `qt_windows` | `QMediaPlayer` de Qt6 | Opciones seleccionables manualmente desde Ajustes. |

### Dependencias gestionadas en `%APPDATA%\niki\bin\`

| Componente | Ubicacion | Para que sirve |
| :--- | :--- | :--- |
| `libVLC` | `bin\vlc\` (`libvlc.dll`, `libvlccore.dll`, `plugins\`) | Motor principal de video con aceleracion por hardware. |
| `FFmpeg` + `FFprobe` | `bin\ffmpeg.exe`, `bin\ffprobe.exe` | Union de pistas HD, conversion a MP3 y comprobacion de archivos. |
| `Deno` | `bin\deno.exe` | Runtime JavaScript utilizado por `yt-dlp` para firmas actuales de YouTube. |
| `yt-dlp` | Embebido en `Niki.exe` (respaldo `bin\yt-dlp.exe`) | Consulta de metadatos, formatos y descarga multiplataforma. |
| `PyAV` | Embebido en `Niki.exe` | Motor alternativo de reproduccion integrado. |

Cuando falta `libVLC` o se instala desde **Instalar dependencias**, Niki lo activa en memoria en caliente (`--plugin-path`, `PYTHON_VLC_MODULE_PATH`, `VLC_PLUGIN_PATH` y `os.add_dll_directory`) sin exigir reinicio ni permisos de administrador.

### Estructura de carpetas en el equipo

| Ruta | Contenido |
| :--- | :--- |
| `%APPDATA%\niki\config\` | `config.json`, `qt_media_guard.json` y `tools_state.json`. |
| `%APPDATA%\niki\data\` | `library.json` (favoritos, historial, suscripciones, busquedas) y `downloads_index.json`. |
| `%APPDATA%\niki\cache\` | Miniaturas, cache de busquedas, perfiles de canal, cache de `yt-dlp` y aviso `chime_done.wav`. |
| `%APPDATA%\niki\bin\` | Binarios portables (`ffmpeg.exe`, `ffprobe.exe`, `deno.exe`, `vlc\`). |
| `%APPDATA%\niki\tmp\` | Archivos temporales de descarga y remux con limpieza automatica. |
| `%APPDATA%\niki\logs\` | Registro rotativo `niki.log` (1 MB, 3 copias) para diagnostico sin consola. |
| `Musica\Niki` y `Videos\Niki` | Destino final de los archivos descargados por el usuario. |

---

## Atajos de teclado

| Atajo | Accion |
| :--- | :--- |
| `Ctrl + L` | Enfocar la barra de busqueda global. |
| `Ctrl + D` | Alternar entre tema claro y tema oscuro. |
| `Ctrl + J` | Abrir el Inspector JSON (copiar, exportar o importar resultados). |
| `Espacio` | Reproducir o pausar cuando el cursor no esta en la barra de busqueda. |
| `F11` | Entrar o salir de pantalla completa en el reproductor. |
| `Esc` | Salir de pantalla completa. |

---

## Requisitos del sistema

| Recurso | Minimo | Recomendado (uso comodo) |
| :--- | :--- | :--- |
| Sistema operativo | Windows 10 x64 (1809 / LTSC 2019) | Windows 10 22H2 / LTSC 2021 o Windows 11 22H2–24H2 / LTSC 2024 |
| Procesador | Doble nucleo x64 a 1.8 GHz | Cuatro nucleos x64 o superior con decodificacion de video por GPU |
| Memoria RAM | 4 GB | 8 GB o mas (especialmente en video 1440p/4K) |
| Almacenamiento libre | 350 MB (solo `Niki.exe` + extraccion temporal) | 1.5 GB o mas (incluye `libVLC`, `FFmpeg`, `Deno` y cache) |
| Resolucion de pantalla | `640x480` | `1280x720` hasta `3840x2160` (escalado DPI `100%`–`200%`) |
| Conexion a internet | Requerida para buscar, reproducir en linea y bajar dependencias | Banda ancha estable para video 1080p/4K |
| Permisos | Usuario estandar | Usuario estandar (no requiere administrador) |
| Componentes de Microsoft Store | Ninguno | Ninguno (no necesita Media Feature Pack) |

---

## Seguridad y privacidad

- **Sin privilegios de administrador:** El manifiesto de `Niki.exe` usa `asInvoker`. No modifica rutas del sistema, servicios ni claves protegidas del registro; las dependencias externas se guardan dentro del perfil del usuario (`%APPDATA%\niki\bin\`).
- **Codigo fuente auditable:** Todo el comportamiento de red, interfaz y manejo de archivos esta en los archivos Python del repositorio y puede revisarse antes de compilar.
- **Sin anuncios, sin Chromium y sin telemetria:** La interfaz corre en PyQt6 nativo. No envia analiticas, no abre un navegador oculto y no requiere cuentas ni inicio de sesion para las funciones locales.
- **Datos locales:** Favoritos, historial, suscripciones y descargas se quedan exclusivamente en el equipo. El usuario puede limpiar la cache desde **Ajustes** en cualquier momento.
- **Verificacion TLS actualizada:** `Niki.exe` incluye el almacen de certificados CA de `certifi`, evitando errores SSL o conexiones inseguras en equipos Windows LTSC recien instalados.
- **Descargas y subprocesos controlados:** Los binarios descargados desde **Instalar dependencias** se validan antes de moverse a `bin\` (tamano minimo, formato ZIP valido y ejecucion silenciosa de comprobacion de version). En modo compilado no se ejecuta `pip install`.
- **Sobre el aviso de Windows Defender SmartScreen:** `Niki.exe` se distribuye como ejecutable unico (`--onefile`) creado con PyInstaller y sin certificado comercial de firma de codigo. Es habitual que Windows muestre una advertencia de editor desconocido la primera vez. Puedes comprobar la integridad comparando el hash SHA-256 o compilar el ejecutable tu mismo desde el codigo fuente.

---

## Compilar desde el codigo fuente

Requisitos de compilacion: Windows x64 con Python 3.10 o superior (probado en Python 3.14).

```powershell
# Opcion 1: flujo completo en Windows (instala dependencias de build, compila y verifica)
.\build_niki.bat

# Opcion 2: ejecutar cada paso por separado
python -m pip install -r requirements.txt
python build_niki.py
python verify_niki.py
```

El resultado se genera en `dist\Niki.exe` sin ventana de consola (`console=False`), con `upx=False` para evitar falsos positivos y corrupcion de librerias de Qt, y con las librerias de ejecucion `vcruntime140*.dll` y `msvcp140*.dll` incluidas para equipos recien formateados.

---

## Autoria

Niki fue programada por una persona con asistencia de inteligencia artificial, tanto en la estructura de codigo como en tareas de refactorizacion, depuracion y documentacion. El codigo fuente permanece abierto para su revision y compilacion directa.
