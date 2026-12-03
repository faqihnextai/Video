"""Tab 4: Video Compression mirroring easy-media-compress profiles via PyAV."""

from __future__ import annotations

import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Callable

from core.compressor import PROFILE_CRF, PROFILE_LABELS, batch_compress_videos
from core.video_io import CancelledError
from .widgets import FileSelectorPanel, TaskProgressPanel


class CompressTab(ttk.Frame):
    """GUI tab for batch video compression using easy-media-compress profiles."""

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
        self._worker: threading.Thread | None = None

        self._build_ui()

    def _build_ui(self) -> None:
        pane = ttk.PanedWindow(self, orient="horizontal")
        pane.pack(fill="both", expand=True)

        self.selector = FileSelectorPanel(
            pane,
            title="Pilih Video untuk Dikompres",
            default_workspace_root=self.workspace_root,
        )
        pane.add(self.selector, weight=3)

        right = ttk.Frame(pane, padding=(10, 0, 0, 0))
        pane.add(right, weight=4)

        prof_box = ttk.LabelFrame(right, text="Profil Kompresi (Sesuai easy-media-compress)", padding=8)
        prof_box.pack(fill="x", pady=(0, 8))

        self.profile_var = tk.StringVar(value=PROFILE_CRF)
        grid = ttk.Frame(prof_box)
        grid.pack(fill="x")
        for idx, (pid, label) in enumerate(PROFILE_LABELS.items()):
            ttk.Radiobutton(grid, text=label, variable=self.profile_var, value=pid).grid(
                row=idx // 2,
                column=idx % 2,
                sticky="w",
                padx=8,
                pady=3,
            )

        adv_row = ttk.Frame(prof_box)
        adv_row.pack(fill="x", pady=(8, 0))
        ttk.Label(adv_row, text="CRF (untuk profil MP4):").pack(side="left")
        self.crf_var = tk.IntVar(value=30)
        ttk.Spinbox(adv_row, from_=18, to=36, textvariable=self.crf_var, width=5).pack(side="left", padx=(4, 12))

        ttk.Label(adv_row, text="Preset:").pack(side="left")
        self.preset_var = tk.StringVar(value="slow")
        ttk.Combobox(
            adv_row,
            textvariable=self.preset_var,
            values=("ultrafast", "veryfast", "fast", "medium", "slow"),
            state="readonly",
            width=10,
        ).pack(side="left", padx=(4, 0))

        out_box = ttk.LabelFrame(right, text="Pengaturan Output", padding=8)
        out_box.pack(fill="x", pady=(0, 8))

        self.replace_original_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            out_box,
            text="Ganti file asli langsung (video lama -> Recycle Bin, tanpa folder/akhiran _compressed)",
            variable=self.replace_original_var,
            command=self._toggle_output_controls,
        ).pack(anchor="w", pady=(0, 6))

        out_row = ttk.Frame(out_box)
        out_row.pack(fill="x", pady=(0, 6))
        ttk.Label(out_row, text="Folder Output Terpisah:").pack(side="left", padx=(0, 6))
        default_out = self.workspace_root.parent / "Video_Compressed"
        self.output_dir_var = tk.StringVar(value=str(default_out))
        self.output_entry = ttk.Entry(out_row, textvariable=self.output_dir_var)
        self.output_entry.pack(side="left", fill="x", expand=True, padx=(0, 6))
        self.browse_btn = ttk.Button(out_row, text="Pilih...", command=self._browse_output)
        self.browse_btn.pack(side="right")

        self.overwrite_var = tk.BooleanVar(value=False)
        self.overwrite_chk = ttk.Checkbutton(
            out_box,
            text="Timpa jika file output sudah ada (untuk mode folder terpisah / beda ekstensi)",
            variable=self.overwrite_var,
        )
        self.overwrite_chk.pack(anchor="w")

        self._toggle_output_controls()

        self.start_btn = ttk.Button(right, text="▶ Mulai Kompres Video Terpilih", command=self.start_compress)
        self.start_btn.pack(anchor="w", pady=(0, 8))

        self.progress_panel = TaskProgressPanel(right, title="Progress & Log Kompresi")
        self.progress_panel.pack(fill="both", expand=True)

    def _toggle_output_controls(self) -> None:
        replace_mode = bool(self.replace_original_var.get())
        state = "disabled" if replace_mode else "normal"
        self.output_entry.config(state=state)
        self.browse_btn.config(state=state)

    def _browse_output(self) -> None:
        folder = filedialog.askdirectory(initialdir=self.output_dir_var.get())
        if folder:
            self.output_dir_var.set(folder)

    def start_compress(self) -> None:
        if self._worker and self._worker.is_alive():
            return
        files = self.selector.get_checked_files()
        if not files:
            messagebox.showwarning("Belum Ada Video", "Centang minimal 1 video pada daftar di sebelah kiri.")
            return

        replace_original = bool(self.replace_original_var.get())
        output_root = None if replace_original else Path(self.output_dir_var.get().strip())
        profile = self.profile_var.get()
        crf = int(self.crf_var.get())
        preset = self.preset_var.get()
        overwrite = bool(self.overwrite_var.get())

        self.start_btn.config(state="disabled")
        self.set_busy(True)
        self.progress_panel.clear_log()
        self.progress_panel.begin(f"Mengompres {len(files)} video ({PROFILE_LABELS.get(profile, profile)})...")

        def _worker():
            try:
                results = batch_compress_videos(
                    files,
                    source_root=self.selector.source_root,
                    output_root=output_root,
                    profile=profile,
                    crf=crf,
                    preset=preset,
                    overwrite=overwrite,
                    replace_original=replace_original,
                    cancel_event=self.progress_panel.cancel_event,
                    on_item_progress=lambda idx, total, src, sec, dur: self.after(
                        0,
                        lambda i=idx, t=total, s=src, sc=sec, d=dur: self.progress_panel.set_progress(
                            ((i - 1) + (sc / max(0.1, d))) / t * 100.0,
                            f"[{i}/{t}] Mengompres {s.name} ({sc:.1f}/{d:.1f} dtk)",
                        ),
                    ),
                    on_log=lambda line: self.after(0, lambda l=line: self.progress_panel.append_log(l)),
                )
                done = sum(1 for r in results if r.status == "done")
                skip = sum(1 for r in results if r.status == "skipped")
                fail = sum(1 for r in results if r.status == "failed")
                summary = f"Selesai — Berhasil: {done}, Dilewati: {skip}, Gagal: {fail}"
                replacements = {
                    r.source: r.output
                    for r in results
                    if r.status == "done" and replace_original and r.source != r.output
                }
                self.after(0, lambda rep=replacements: self.selector.apply_replacements(rep))
                self.after(0, lambda: self.progress_panel.finish(summary))
            except CancelledError as exc:
                self.after(0, lambda m=str(exc): self.progress_panel.append_log(m))
                self.after(0, lambda: self.progress_panel.finish("Dibatalkan oleh pengguna."))
            except Exception as exc:
                self.after(0, lambda m=str(exc): self.progress_panel.append_log(f"[ERROR] {m}"))
                self.after(0, lambda: self.progress_panel.finish("Terjadi kesalahan kompresi."))
            finally:
                self.after(0, lambda: self.start_btn.config(state="normal"))
                self.after(0, lambda: self.set_busy(False))

        self._worker = threading.Thread(target=_worker, daemon=True)
        self._worker.start()
