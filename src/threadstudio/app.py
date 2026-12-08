"""Application entry point for Threads Studio Pro."""
from __future__ import annotations

import logging
import os
import sys

from .core.platform_utils import asset_path, configure_runtime_environment

configure_runtime_environment()

# Force consistent PyQt6 binding before importing fluent_blue
os.environ.setdefault("FLUENT_BLUE_QT_BINDING", "PyQt6")

from fluent_blue import ThemeManager  # noqa: E402
from fluent_blue.compatibility.qt import QApplication, QIcon  # noqa: E402

from .assets_gen import ensure_sample_assets  # noqa: E402
from .core.config import AppSettings  # noqa: E402
from .ui.main_window import ThreadsStudioWindow  # noqa: E402


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    ensure_sample_assets()
    settings = AppSettings.load()

    app = QApplication.instance() or QApplication(sys.argv)
    app.setApplicationName("Threads Studio Pro")
    icon_file = asset_path("app_icon.ico") if sys.platform == "win32" and asset_path("app_icon.ico").exists() else asset_path("app_icon.png")
    if icon_file.exists():
        app.setWindowIcon(QIcon(str(icon_file)))
    ThemeManager.set_theme(settings.theme if settings.theme in ("dark", "light", "high-contrast") else "dark")

    win = ThreadsStudioWindow(settings)
    if icon_file.exists():
        win.setWindowIcon(QIcon(str(icon_file)))
    win.show()
    win.raise_()
    win.activateWindow()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())

