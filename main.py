"""Entry point for the EhViewer Manga Migrator PyQt6 application."""

from __future__ import annotations

import sys
from pathlib import Path

# Ensure sibling modules resolve regardless of working directory
APP_DIR = Path(__file__).resolve().parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from PyQt6.QtGui import QFont
from PyQt6.QtWidgets import QApplication

from main_window import MainWindow


def main() -> int:
    app = QApplication(sys.argv)
    app.setApplicationName("EhViewer Migrator")
    font = QFont("Microsoft YaHei UI", 9)
    app.setFont(font)

    win = MainWindow()
    win.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
