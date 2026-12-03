"""Tab 2: Instant Batch MP4 Metadata Editor (Direct GUI + CSV / Excel via Mutagen)."""

from __future__ import annotations

import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Callable

from tkinterdnd2 import DND_FILES

from core.metadata import (
    METADATA_FIELDS,
    apply_metadata_batch,
    export_metadata_table,
    import_metadata_table,
    read_mp4_metadata,
)
from core.video_io import scan_videos
from .widgets import parse_dnd_paths


class MetadataTab(ttk.Frame):
    """GUI tab for instant MP4 metadata editing, CSV/Excel import/export, and bulk fill."""

    def __init__(
        self,
        parent: tk.Widget,
        *,
        workspace_root: Path,
        set_busy_callback: Callable[[bool], None],
    ) -> None:
        super().__init__(parent, padding=10)
        self.workspace_root = workspace_root
        self.set_busy = set_busy_callback
        self.base_root: Path | None = workspace_root
        self.records: list[dict] = []
        self._selected_index: int | None = None

        self._build_ui()

    def _build_ui(self) -> None:
        bar1 = ttk.Frame(self)
        bar1.pack(fill="x", pady=(0, 6))
        ttk.Button(bar1, text="Muat Workspace", command=self.load_workspace).pack(side="left", padx=(0, 4))
        ttk.Button(bar1, text="+ Folder", command=self.add_folder).pack(side="left", padx=(0, 4))
        ttk.Button(bar1, text="+ File MP4", command=self.add_files).pack(side="left", padx=(0, 4))
        ttk.Button(bar1, text="Kosongkan", command=self.clear_all).pack(side="left", padx=(0, 12))

        ttk.Button(bar1, text="Export Excel / CSV...", command=self.export_table).pack(side="left", padx=(0, 4))
        ttk.Button(bar1, text="Import Excel / CSV...", command=self.import_table).pack(side="left", padx=(0, 8))
        self.apply_btn_top = ttk.Button(
            bar1,
            text="⚡ Simpan ke MP4",
            command=self.apply_all,
        )
        self.apply_btn_top.pack(side="right")

        bar2 = ttk.Frame(self)
        bar2.pack(fill="x", pady=(0, 6))
        ttk.Button(bar2, text="Auto Title = Nama File", command=self.bulk_title_from_filename).pack(
            side="left", padx=(0, 4)
        )
        ttk.Button(bar2, text="Auto Album = Nama Folder", command=self.bulk_album_from_folder).pack(
            side="left", padx=(0, 12)
        )

        self.clear_old_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            bar2,
            text="Hapus tag lama (Game DVR, dll.) sebelum simpan",
            variable=self.clear_old_var,
        ).pack(side="left", padx=(0, 12))

        self.save_mode_var = tk.StringVar(value="inplace")
        ttk.Radiobutton(bar2, text="Simpan Langsung ke File", variable=self.save_mode_var, value="inplace").pack(
            side="left", padx=(0, 6)
        )
        ttk.Radiobutton(bar2, text="Salin ke Folder Baru", variable=self.save_mode_var, value="copy").pack(
            side="left", padx=(0, 6)
        )

        # Pack bottom controls & editor BEFORE expandable table so buttons never get clipped on high-DPI screens
        bottom = ttk.Frame(self)
        bottom.pack(side="bottom", fill="x")
        self.apply_btn = ttk.Button(
            bottom,
            text="⚡ Simpan Semua Metadata ke MP4 (Instan via Mutagen)",
            command=self.apply_all,
        )
        self.apply_btn.pack(side="left", padx=(0, 12))
        self.status_var = tk.StringVar(value="Siap. Muat video atau import CSV/Excel.")
        ttk.Label(bottom, textvariable=self.status_var).pack(side="left", fill="x", expand=True)

        edit_box = ttk.LabelFrame(self, text="Edit Baris Terpilih (atau Terapkan Nilai Sama ke Semua Baris)", padding=8)
        edit_box.pack(side="bottom", fill="x", pady=(0, 8))

        self.field_vars: dict[str, tk.StringVar] = {}
        form = ttk.Frame(edit_box)
        form.pack(fill="x")
        for idx, field in enumerate(METADATA_FIELDS):
            r = idx // 5
            c = (idx % 5) * 2
            ttk.Label(form, text=field.replace("_", " ").title()).grid(row=r, column=c, sticky="w", padx=4, pady=2)
            var = tk.StringVar()
            self.field_vars[field] = var
            ttk.Entry(form, textvariable=var, width=18).grid(row=r, column=c + 1, sticky="ew", padx=(0, 8), pady=2)
            form.columnconfigure(c + 1, weight=1)

        row_btns = ttk.Frame(edit_box)
        row_btns.pack(fill="x", pady=(6, 0))
        ttk.Button(row_btns, text="Update Baris Ini", command=self._update_selected_row).pack(side="left", padx=(0, 6))
        ttk.Button(
            row_btns,
            text="Terapkan Field Non-Kosong ke Semua Baris",
            command=self._apply_non_empty_to_all,
        ).pack(side="left", padx=(0, 6))

        table_frame = ttk.Frame(self)
        table_frame.pack(fill="both", expand=True, pady=(0, 8))

        cols = ["file_name", "title", "artist", "album", "date", "genre", "comment", "description"]
        self.tree = ttk.Treeview(table_frame, columns=cols, show="headings", selectmode="browse")
        widths = {
            "file_name": 220,
            "title": 180,
            "artist": 140,
            "album": 130,
            "date": 70,
            "genre": 90,
            "comment": 140,
            "description": 180,
        }
        for col in cols:
            self.tree.heading(col, text=col.replace("_", " ").title())
            self.tree.column(col, width=widths.get(col, 120), anchor="w")

        ysb = ttk.Scrollbar(table_frame, orient="vertical", command=self.tree.yview)
        xsb = ttk.Scrollbar(table_frame, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=ysb.set, xscrollcommand=xsb.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        ysb.grid(row=0, column=1, sticky="ns")
        xsb.grid(row=1, column=0, sticky="ew")
        table_frame.rowconfigure(0, weight=1)
        table_frame.columnconfigure(0, weight=1)

        self.tree.bind("<<TreeviewSelect>>", self._on_row_select)
        self.tree.drop_target_register(DND_FILES)
        self.tree.dnd_bind("<<Drop>>", self._on_drop)

    def _on_drop(self, event) -> None:
        self._add_paths(parse_dnd_paths(event.data))

    def load_workspace(self) -> None:
        if not self.workspace_root.is_dir():
            return
        self.base_root = self.workspace_root
        self.records.clear()
        self._add_paths([self.workspace_root])

    def add_folder(self) -> None:
        folder = filedialog.askdirectory(initialdir=str(self.workspace_root))
        if folder:
            p = Path(folder)
            if self.base_root is None or not self.records:
                self.base_root = p
            self._add_paths([p])

    def add_files(self) -> None:
        selected = filedialog.askopenfilenames(
            initialdir=str(self.workspace_root),
            filetypes=[("MP4/M4V files", "*.mp4 *.m4v *.mov"), ("All files", "*.*")],
        )
        if selected:
            self._add_paths([Path(s) for s in selected])

    def _add_paths(self, paths: list[Path]) -> None:
        found = [p for p in scan_videos(paths) if p.suffix.lower() in {".mp4", ".m4v", ".mov"}]
        existing = {r["path"] for r in self.records}
        added = 0
        for f in found:
            if f in existing:
                continue
            try:
                tags = read_mp4_metadata(f)
            except Exception:
                tags = {k: "" for k in METADATA_FIELDS}
            self.records.append({"path": f, "clear_existing": False, "tags": tags})
            existing.add(f)
            added += 1
        self._refresh_table()
        self.status_var.set(f"{len(self.records)} file MP4 dimuat (+{added} baru).")

    def clear_all(self) -> None:
        self.records.clear()
        self._selected_index = None
        self._refresh_table()
        self.status_var.set("Daftar dikosongkan.")

    def _refresh_table(self) -> None:
        self.tree.delete(*self.tree.get_children())
        for idx, rec in enumerate(self.records):
            t = rec["tags"]
            vals = (
                rec["path"].name,
                t.get("title", ""),
                t.get("artist", ""),
                t.get("album", ""),
                t.get("date", ""),
                t.get("genre", ""),
                t.get("comment", ""),
                t.get("description", ""),
            )
            self.tree.insert("", "end", iid=str(idx), values=vals)

    def _on_row_select(self, _event) -> None:
        sel = self.tree.selection()
        if not sel:
            return
        idx = int(sel[0])
        self._selected_index = idx
        tags = self.records[idx]["tags"]
        for k, var in self.field_vars.items():
            var.set(tags.get(k, ""))

    def _update_selected_row(self) -> None:
        if self._selected_index is None or not (0 <= self._selected_index < len(self.records)):
            messagebox.showinfo("Pilih Baris", "Pilih salah satu baris video pada tabel terlebih dahulu.")
            return
        rec = self.records[self._selected_index]
        for k, var in self.field_vars.items():
            rec["tags"][k] = var.get().strip()
        self._refresh_table()
        self.tree.selection_set(str(self._selected_index))

    def _apply_non_empty_to_all(self) -> None:
        if not self.records:
            return
        updates = {k: var.get().strip() for k, var in self.field_vars.items() if var.get().strip() != ""}
        if not updates:
            messagebox.showinfo("Kosong", "Isi minimal satu kolom di form bawah untuk diterapkan ke semua baris.")
            return
        for rec in self.records:
            rec["tags"].update(updates)
        self._refresh_table()
        self.status_var.set(f"Kolom {list(updates.keys())} diterapkan ke {len(self.records)} baris.")

    def bulk_title_from_filename(self) -> None:
        for rec in self.records:
            rec["tags"]["title"] = rec["path"].stem
        self._refresh_table()
        self.status_var.set("Title semua baris diisi dari nama file.")

    def bulk_album_from_folder(self) -> None:
        for rec in self.records:
            rec["tags"]["album"] = rec["path"].parent.name
        self._refresh_table()
        self.status_var.set("Album semua baris diisi dari nama folder.")

    def export_table(self) -> None:
        if not self.records:
            messagebox.showwarning("Daftar Kosong", "Muat file MP4 terlebih dahulu sebelum export template.")
            return
        out = filedialog.asksaveasfilename(
            defaultextension=".xlsx",
            initialfile="metadata_video.xlsx",
            filetypes=[("Excel Workbook", "*.xlsx"), ("CSV File", "*.csv")],
        )
        if not out:
            return
        try:
            count = export_metadata_table([r["path"] for r in self.records], Path(out), base_root=self.base_root)
            self.status_var.set(f"Template berhasil diexport ({count} baris): {Path(out).name}")
            messagebox.showinfo("Export Berhasil", f"{count} baris metadata berhasil disimpan ke:\n{out}")
        except Exception as exc:
            messagebox.showerror("Export Gagal", str(exc))

    def import_table(self) -> None:
        src = filedialog.askopenfilename(
            filetypes=[("Excel / CSV", "*.xlsx *.xlsm *.csv"), ("All files", "*.*")],
        )
        if not src:
            return
        try:
            imported = import_metadata_table(Path(src), base_root=self.base_root)
            if not imported:
                messagebox.showwarning("Kosong", "Tidak ada baris valid di file CSV/Excel.")
                return
            self.records = imported
            self._selected_index = None
            self._refresh_table()
            self.status_var.set(f"Berhasil mengimpor {len(imported)} baris dari {Path(src).name}.")
        except Exception as exc:
            messagebox.showerror("Import Gagal", str(exc))

    def apply_all(self) -> None:
        if not self.records:
            messagebox.showwarning("Kosong", "Belum ada file MP4 di daftar.")
            return

        output_root: Path | None = None
        if self.save_mode_var.get() == "copy":
            picked = filedialog.askdirectory(title="Pilih Folder Tujuan Salinan MP4")
            if not picked:
                return
            output_root = Path(picked)

        force_clear = bool(self.clear_old_var.get())
        self.apply_btn.config(state="disabled")
        self.apply_btn_top.config(state="disabled")
        self.set_busy(True)
        self.status_var.set(f"Menyimpan metadata ke {len(self.records)} file MP4...")

        def _worker():
            ok_count, fail_count = apply_metadata_batch(
                self.records,
                force_clear_existing=force_clear,
                output_root=output_root,
                base_root=self.base_root,
            )
            msg = f"Selesai! Berhasil: {ok_count}, Gagal: {fail_count}"
            self.after(0, lambda: self.status_var.set(msg))
            self.after(0, lambda: self.apply_btn.config(state="normal"))
            self.after(0, lambda: self.apply_btn_top.config(state="normal"))
            self.after(0, lambda: self.set_busy(False))
            self.after(0, lambda: messagebox.showinfo("Metadata MP4", msg))

        threading.Thread(target=_worker, daemon=True).start()
