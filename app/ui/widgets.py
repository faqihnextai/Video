"""Reusable Tkinter + TkinterDnD widgets for batch file selection and task progress."""

from __future__ import annotations

import re
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, ttk
from typing import Callable

from tkinterdnd2 import DND_FILES

from core.video_io import scan_videos


def parse_dnd_paths(raw_data: str) -> list[Path]:
    """Parse TkinterDnD DND_FILES string (supporting {braced paths with spaces})."""
    tokens = re.findall(r"\{([^}]+)\}|([^\s]+)", raw_data or "")
    paths: list[Path] = []
    for braced, plain in tokens:
        val = (braced or plain).strip()
        if val:
            paths.append(Path(val))
    return paths


class FileSelectorPanel(ttk.LabelFrame):
    """Checkbox file/folder list with Drag & Drop, search filter, and batch selection."""

    def __init__(
        self,
        parent: tk.Widget,
        *,
        title: str = "Pilih Video",
        default_workspace_root: Path,
        on_highlight: Callable[[Path], None] | None = None,
    ) -> None:
        super().__init__(parent, text=title, padding=8)
        self.default_workspace_root = default_workspace_root
        self.on_highlight = on_highlight

        self.all_files: list[Path] = []
        self.checked_set: set[Path] = set()
        self.source_root: Path | None = default_workspace_root

        self._build_ui()

    def _build_ui(self) -> None:
        btn_row1 = ttk.Frame(self)
        btn_row1.pack(fill="x", pady=(0, 4))
        ttk.Button(btn_row1, text="Muat Workspace", command=self.load_workspace).pack(side="left", padx=(0, 4))
        ttk.Button(btn_row1, text="+ Folder", command=self.add_folder_dialog).pack(side="left", padx=(0, 4))
        ttk.Button(btn_row1, text="+ File", command=self.add_files_dialog).pack(side="left", padx=(0, 4))
        ttk.Button(btn_row1, text="Kosongkan", command=self.clear).pack(side="right")

        btn_row2 = ttk.Frame(self)
        btn_row2.pack(fill="x", pady=(0, 6))
        ttk.Button(btn_row2, text="Centang Semua", command=self.check_visible).pack(side="left", padx=(0, 4))
        ttk.Button(btn_row2, text="Lepas Centang", command=self.uncheck_visible).pack(side="left", padx=(0, 4))
        self.count_var = tk.StringVar(value="0 / 0 dipilih")
        ttk.Label(btn_row2, textvariable=self.count_var).pack(side="right")

        search_row = ttk.Frame(self)
        search_row.pack(fill="x", pady=(0, 6))
        ttk.Label(search_row, text="Filter:").pack(side="left", padx=(0, 6))
        self.search_var = tk.StringVar()
        self.search_var.trace_add("write", lambda *_: self._refresh_tree())
        ttk.Entry(search_row, textvariable=self.search_var).pack(side="left", fill="x", expand=True)

        tree_frame = ttk.Frame(self)
        tree_frame.pack(fill="both", expand=True)

        self.tree = ttk.Treeview(
            tree_frame,
            columns=("checked", "folder", "name", "size"),
            show="headings",
            selectmode="browse",
        )
        self.tree.heading("checked", text="Pilih")
        self.tree.heading("folder", text="Folder")
        self.tree.heading("name", text="Nama File")
        self.tree.heading("size", text="Ukuran")

        self.tree.column("checked", width=48, anchor="center", stretch=False)
        self.tree.column("folder", width=130, anchor="w")
        self.tree.column("name", width=210, anchor="w")
        self.tree.column("size", width=72, anchor="e", stretch=False)

        ysb = ttk.Scrollbar(tree_frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=ysb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        ysb.pack(side="right", fill="y")

        self.tree.bind("<Button-1>", self._on_tree_click)
        self.tree.bind("<<TreeviewSelect>>", self._on_tree_select)
        self.tree.bind("<space>", self._on_space_toggle)

        self.drop_hint = ttk.Label(
            self,
            text="Tip: Drag & Drop file/folder video ke daftar di atas, atau klik kolom 'Pilih' untuk centang.",
            foreground="#555555",
        )
        self.drop_hint.pack(fill="x", pady=(6, 0))

        self.tree.drop_target_register(DND_FILES)
        self.tree.dnd_bind("<<Drop>>", self._on_drop)

    def _on_drop(self, event) -> None:
        paths = parse_dnd_paths(event.data)
        self.add_paths(paths, check_added=True)

    def load_workspace(self) -> None:
        if not self.default_workspace_root.is_dir():
            return
        self.source_root = self.default_workspace_root
        files = scan_videos([self.default_workspace_root])
        self.all_files = files
        self.checked_set = set(files)
        self._refresh_tree()

    def add_folder_dialog(self) -> None:
        folder = filedialog.askdirectory(initialdir=str(self.default_workspace_root))
        if folder:
            p = Path(folder)
            if self.source_root is None or not self.all_files:
                self.source_root = p
            self.add_paths([p], check_added=True)

    def add_files_dialog(self) -> None:
        selected = filedialog.askopenfilenames(
            initialdir=str(self.default_workspace_root),
            filetypes=[("Video files", "*.mp4 *.mkv *.mov *.webm *.avi *.m4v"), ("All files", "*.*")],
        )
        if selected:
            self.add_paths([Path(s) for s in selected], check_added=True)

    def add_paths(self, paths: list[Path], *, check_added: bool = True) -> None:
        found = scan_videos(paths)
        existing = set(self.all_files)
        for f in found:
            if f not in existing:
                self.all_files.append(f)
                existing.add(f)
            if check_added:
                self.checked_set.add(f)
        self._refresh_tree()

    def clear(self) -> None:
        self.all_files.clear()
        self.checked_set.clear()
        self._refresh_tree()

    def apply_replacements(self, replacements: dict[Path, Path]) -> None:
        """Update tracked file paths after in-place replace (e.g. .mkv -> .mp4) and refresh sizes."""
        if replacements:
            new_all: list[Path] = []
            for f in self.all_files:
                target = replacements.get(f, f)
                if target not in new_all:
                    new_all.append(target)
                if f in self.checked_set:
                    self.checked_set.discard(f)
                    self.checked_set.add(target)
            self.all_files = new_all
        self._refresh_tree()

    def _visible_files(self) -> list[Path]:
        q = self.search_var.get().strip().lower()
        if not q:
            return self.all_files
        return [f for f in self.all_files if q in str(f).lower()]

    def check_visible(self) -> None:
        for f in self._visible_files():
            self.checked_set.add(f)
        self._refresh_tree()

    def uncheck_visible(self) -> None:
        for f in self._visible_files():
            self.checked_set.discard(f)
        self._refresh_tree()

    def get_checked_files(self) -> list[Path]:
        return [f for f in self.all_files if f in self.checked_set]

    def _refresh_tree(self) -> None:
        self.tree.delete(*self.tree.get_children())
        for f in self._visible_files():
            mark = "[✓]" if f in self.checked_set else "[ ]"
            folder_lbl = self._folder_label(f)
            size_mb = f.stat().st_size / (1024 * 1024) if f.exists() else 0.0
            self.tree.insert("", "end", iid=str(f), values=(mark, folder_lbl, f.name, f"{size_mb:.1f} MB"))
        self.count_var.set(f"{len(self.checked_set)} / {len(self.all_files)} dipilih")

    def _folder_label(self, path: Path) -> str:
        if self.source_root is not None:
            try:
                rel_parent = path.resolve().relative_to(self.source_root.resolve()).parent
                return "." if str(rel_parent) == "." else str(rel_parent).replace("\\", "/")
            except ValueError:
                pass
        return path.parent.name

    def _toggle_iid(self, iid: str) -> None:
        p = Path(iid)
        if p in self.checked_set:
            self.checked_set.discard(p)
        else:
            self.checked_set.add(p)
        mark = "[✓]" if p in self.checked_set else "[ ]"
        vals = list(self.tree.item(iid, "values"))
        if vals:
            vals[0] = mark
            self.tree.item(iid, values=vals)
        self.count_var.set(f"{len(self.checked_set)} / {len(self.all_files)} dipilih")

    def _on_tree_click(self, event) -> None:
        region = self.tree.identify("region", event.x, event.y)
        if region != "cell":
            return
        col = self.tree.identify_column(event.x)
        iid = self.tree.identify_row(event.y)
        if iid and col == "#1":
            self._toggle_iid(iid)

    def _on_space_toggle(self, _event) -> None:
        sel = self.tree.selection()
        if sel:
            self._toggle_iid(sel[0])

    def _on_tree_select(self, _event) -> None:
        sel = self.tree.selection()
        if sel and self.on_highlight:
            self.on_highlight(Path(sel[0]))


class TaskProgressPanel(ttk.LabelFrame):
    """Progress bar, status label, cancel button, and scrollable log console."""

    def __init__(self, parent: tk.Widget, *, title: str = "Status & Log Proses") -> None:
        super().__init__(parent, text=title, padding=8)
        self.cancel_event = threading.Event()
        self._build_ui()

    def _build_ui(self) -> None:
        top = ttk.Frame(self)
        top.pack(fill="x", pady=(0, 6))
        self.status_var = tk.StringVar(value="Siap.")
        ttk.Label(top, textvariable=self.status_var).pack(side="left", fill="x", expand=True)
        self.cancel_btn = ttk.Button(top, text="Batal / Stop", command=self.request_cancel, state="disabled")
        self.cancel_btn.pack(side="right")

        self.progress = ttk.Progressbar(self, mode="determinate", maximum=100.0)
        self.progress.pack(fill="x", pady=(0, 6))

        log_frame = ttk.Frame(self)
        log_frame.pack(fill="both", expand=True)
        self.log_text = tk.Text(log_frame, height=8, wrap="word", state="disabled", font=("Consolas", 9))
        ysb = ttk.Scrollbar(log_frame, orient="vertical", command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=ysb.set)
        self.log_text.pack(side="left", fill="both", expand=True)
        ysb.pack(side="right", fill="y")

    def begin(self, label: str) -> None:
        self.cancel_event.clear()
        self.cancel_btn.config(state="normal")
        self.status_var.set(label)
        self.progress["value"] = 0.0

    def finish(self, label: str) -> None:
        self.cancel_btn.config(state="disabled")
        self.status_var.set(label)
        self.progress["value"] = 100.0

    def request_cancel(self) -> None:
        self.cancel_event.set()
        self.status_var.set("Menghentikan setelah proses item saat ini...")
        self.cancel_btn.config(state="disabled")

    def set_progress(self, percent: float, status: str | None = None) -> None:
        self.progress["value"] = max(0.0, min(100.0, percent))
        if status is not None:
            self.status_var.set(status)

    def append_log(self, line: str) -> None:
        self.log_text.config(state="normal")
        self.log_text.insert("end", line + "\n")
        self.log_text.see("end")
        self.log_text.config(state="disabled")

    def clear_log(self) -> None:
        self.log_text.config(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.config(state="disabled")
