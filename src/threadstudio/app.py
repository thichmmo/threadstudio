"""Application entry point for Threads Studio Pro."""
from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
import os
import sys

# Force consistent PyQt6 binding before importing fluent_blue
os.environ.setdefault("FLUENT_BLUE_QT_BINDING", "PyQt6")

from fluent_blue import ThemeManager  # noqa: E402
from fluent_blue.compatibility.qt import QApplication, QIcon  # noqa: E402

from .assets_gen import ensure_sample_assets  # noqa: E402
from .core.config import AppSettings  # noqa: E402
from .core.platform_utils import asset_path, configure_runtime_environment, writable_data_root  # noqa: E402
from .ui.main_window import ThreadsStudioWindow  # noqa: E402

logger = logging.getLogger("threadstudio")


def _configure_logging() -> None:
    root_logger = logging.getLogger()
    root_logger.setLevel(logging.INFO)

    if not any(isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler) for h in root_logger.handlers):
        if sys.stderr is not None:
            stream_handler = logging.StreamHandler()
            stream_handler.setFormatter(logging.Formatter("%(message)s"))
            root_logger.addHandler(stream_handler)

    if not any(isinstance(h, RotatingFileHandler) for h in root_logger.handlers):
        try:
            log_dir = writable_data_root() / "user_data"
            log_dir.mkdir(parents=True, exist_ok=True)
            log_file = log_dir / "threadstudio.log"
            file_handler = RotatingFileHandler(
                log_file,
                maxBytes=5 * 1024 * 1024,
                backupCount=3,
                encoding="utf-8",
            )
            file_handler.setFormatter(
                logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
            )
            root_logger.addHandler(file_handler)
        except Exception:
            pass


def main() -> int:
    configure_runtime_environment()
    _configure_logging()

    try:
        ensure_sample_assets()
    except Exception as exc:
        logger.warning("Không thể tạo sẵn tệp mẫu (thiếu FFmpeg hoặc thư mục chỉ đọc): %s", exc)

    settings = AppSettings.load()

    app = QApplication.instance() or QApplication(sys.argv)
    app.setApplicationName("Threads Studio Pro")

    ico_path = asset_path("app_icon.ico")
    icon_file = ico_path if sys.platform == "win32" and ico_path.exists() else asset_path("app_icon.png")
    app_icon = QIcon(str(icon_file)) if icon_file.exists() else None
    if app_icon is not None:
        app.setWindowIcon(app_icon)

    ThemeManager.set_theme(settings.theme if settings.theme in ("dark", "light", "high-contrast") else "dark")

    win = ThreadsStudioWindow(settings)
    if app_icon is not None:
        win.setWindowIcon(app_icon)
    win.show()
    win.raise_()
    win.activateWindow()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
