"""Entry point for Python Video Studio Desktop GUI."""

from __future__ import annotations

import sys
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from ui.app_window import VideoStudioApp


def main() -> None:
    workspace_root = APP_DIR.parent
    app = VideoStudioApp(workspace_root=workspace_root)
    app.run()


if __name__ == "__main__":
    main()
