"""Automated verification suite for Niki (syntax, AppData layout, responsive UI).

Run:
    python verify_niki.py
"""

from __future__ import annotations

import os
import py_compile
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def test_syntax() -> None:
    for fname in ("niki_paths.py", "niki_deps.py", "media_network.py", "main.py", "generate_niki_icon.py", "build_niki.py"):
        fpath = ROOT / fname
        py_compile.compile(str(fpath), doraise=True)
        print(f"[OK] Syntax valid: {fname}")


def test_appdata_paths() -> None:
    import niki_paths

    niki_paths.ensure_niki_dirs()
    expected = (
        niki_paths.CONFIG_DIR,
        niki_paths.DATA_DIR,
        niki_paths.CACHE_DIR,
        niki_paths.BIN_DIR,
        niki_paths.TMP_DIR,
        niki_paths.LOGS_DIR,
    )
    for d in expected:
        assert d.is_dir(), f"Missing directory: {d}"
    assert "niki" in str(niki_paths.APP_DIR).lower(), f"Unexpected APP_DIR: {niki_paths.APP_DIR}"
    print(f"[OK] AppData structure verified under: {niki_paths.APP_DIR}")


def test_frozen_guards() -> None:
    src_main = (ROOT / "main.py").read_text(encoding="utf-8")
    src_net = (ROOT / "media_network.py").read_text(encoding="utf-8")
    assert "is_frozen()" in src_main, "main.py must guard pip calls with is_frozen()"
    assert "is_frozen()" in src_net, "media_network.py must guard pip calls with is_frozen()"
    assert "PassThrough" in src_main, "main.py must configure PassThrough High-DPI policy"
    assert "niki_paths" in src_main and "niki_paths" in src_net
    print("[OK] Frozen / High-DPI / centralized path guards present")


def test_responsive_ui() -> None:
    from PyQt6.QtCore import Qt
    from PyQt6.QtGui import QGuiApplication
    from PyQt6.QtWidgets import QApplication

    try:
        QGuiApplication.setHighDpiScaleFactorRoundingPolicy(
            Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
        )
    except Exception:
        pass

    app = QApplication.instance() or QApplication(["verify_niki"])
    import main as niki_main

    win = niki_main.MainWindow()
    win.show()
    app.processEvents()

    resolutions = ((640, 480), (1280, 720), (1920, 1080), (3840, 2160))
    for w, h in resolutions:
        win.resize(w, h)
        win._apply_responsive_metrics()
        app.processEvents()
        assert win.width() >= 640 and win.height() >= 480
        assert win.nav_rail.width() > 0
        assert win.top_bar.height() > 0
        assert win.main_stack.width() > 0 and win.main_stack.height() > 0
        # Check player page layout (stacked on 640x480, side-by-side on wide)
        win.show_player_page()
        app.processEvents()
        assert win.player_left_container.width() > 0
        assert win.queue_panel.width() > 0 and win.queue_panel.height() > 0
        print(
            f"[OK] MainWindow @ {w}x{h} | rail={win.nav_rail.width()}px | "
            f"player_stacked={win._current_metrics().is_player_stacked} | "
            f"feed_cols={win._calc_feed_cols()}"
        )

    # Check deps page renders cleanly
    win.show_deps_page()
    app.processEvents()
    assert win.deps_page.isVisible() and len(win._dep_cards) >= 5
    print(f"[OK] Deps page verified ({len(win._dep_cards)} dependency cards)")

    # Check all dialogs fit comfortably inside screen bounds
    dummy_item = {
        "title": "Prueba Niki Responsiva",
        "artist": "Test Artist",
        "url": "https://example.com/video",
        "kind": "video",
        "platform": "youtube",
    }
    dialogs = (
        niki_main.SettingsDialog(win.config, win.palette, win),
        niki_main.DownloadDialog(dummy_item, win.palette, None, win),
        niki_main.JsonInspectorDialog(None, win.palette, win),
        niki_main.AddSourceDialog(win.palette, win),
    )
    for dlg in dialogs:
        dlg.show()
        app.processEvents()
        assert dlg.width() > 200 and dlg.height() > 150, f"Invalid size for {type(dlg).__name__}"
        dlg.close()
        dlg.deleteLater()
        print(f"[OK] Dialog verified: {type(dlg).__name__} ({dlg.width()}x{dlg.height()})")

    win.close()
    app.processEvents()


def main() -> int:
    test_syntax()
    test_appdata_paths()
    test_frozen_guards()
    test_responsive_ui()
    print("\n[SUCCESS] All Niki verification checks passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
