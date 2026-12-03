"""Main TkinterDnD desktop window hosting Crop, Metadata, Merge, and Compress tabs."""

from __future__ import annotations

import sys
import tkinter as tk
from pathlib import Path
from tkinter import messagebox, ttk

from tkinterdnd2 import TkinterDnD

from .tab_blur import BlurAutomationTab
from .tab_compress import CompressTab
from .tab_crop import CropTab
from .tab_merge import MergeTab
from .tab_metadata import MetadataTab


class VideoStudioApp:
    """Main desktop GUI controller."""

    def __init__(self, workspace_root: Path) -> None:
        self.workspace_root = workspace_root
        self._active_tasks = 0

        if sys.platform.startswith("win"):
            try:
                import ctypes

                ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("DataIntegrasiInovasi.VideoStudio")
            except Exception:
                pass

        self.root = TkinterDnD.Tk()
        self.root.title("Python Video Studio (PyAV + Mutagen — Tanpa FFmpeg CLI)")
        self.root.geometry("1220x780")
        self.root.minsize(980, 640)

        self._build_ui()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    def _build_ui(self) -> None:
        header = ttk.Frame(self.root, padding=(12, 8))
        header.pack(fill="x")
        ttk.Label(
            header,
            text="Video Studio Desktop",
            font=("Segoe UI", 13, "bold"),
        ).pack(side="left")
        ttk.Label(
            header,
            text=f"Workspace: {self.workspace_root}",
            foreground="#555555",
        ).pack(side="right")

        notebook = ttk.Notebook(self.root)
        notebook.pack(fill="both", expand=True, padx=8, pady=(0, 8))

        self.tab_crop = CropTab(notebook, workspace_root=self.workspace_root, set_busy_callback=self._set_busy)
        self.tab_meta = MetadataTab(notebook, workspace_root=self.workspace_root, set_busy_callback=self._set_busy)
        self.tab_merge = MergeTab(notebook, workspace_root=self.workspace_root, set_busy_callback=self._set_busy)
        self.tab_compress = CompressTab(notebook, workspace_root=self.workspace_root, set_busy_callback=self._set_busy)
        self.tab_blur = BlurAutomationTab(notebook, workspace_root=self.workspace_root, set_busy_callback=self._set_busy)

        notebook.add(self.tab_crop, text="  1. Crop Video (Pixel)  ")
        notebook.add(self.tab_meta, text="  2. Metadata MP4 (CSV/Excel)  ")
        notebook.add(self.tab_merge, text="  3. Gabung MP4 (PyAV)  ")
        notebook.add(self.tab_compress, text="  4. Kompres (Easy-Media-Compress)  ")
        notebook.add(self.tab_blur, text="  5. JSON Comments Automation  ")

    def _set_busy(self, busy: bool) -> None:
        if busy:
            self._active_tasks += 1
        else:
            self._active_tasks = max(0, self._active_tasks - 1)

    def _on_close(self) -> None:
        if self._active_tasks > 0:
            if not messagebox.askyesno(
                "Proses Masih Berjalan",
                "Masih ada proses video yang berjalan. Yakin ingin menutup aplikasi?",
            ):
                return
        self.root.destroy()

    def run(self) -> None:
        self.root.mainloop()
