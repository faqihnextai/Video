"""Tab 1: Batch Pixel-Range Video Cropper with visual frame preview."""

from __future__ import annotations

import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Callable

from PIL import Image, ImageTk

from core.cropper import batch_crop_videos
from core.video_io import CancelledError, grab_preview_frame, probe_video
from .widgets import FileSelectorPanel, TaskProgressPanel


class CropTab(ttk.Frame):
    """GUI tab for batch cropping selected videos by pixel range."""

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

        self._preview_pil: Image.Image | None = None
        self._preview_tk: ImageTk.PhotoImage | None = None
        self._preview_dims: tuple[int, int] = (1376, 736)
        self._worker: threading.Thread | None = None

        self._build_ui()

    def _build_ui(self) -> None:
        pane = ttk.PanedWindow(self, orient="horizontal")
        pane.pack(fill="both", expand=True)

        self.selector = FileSelectorPanel(
            pane,
            title="Daftar Video (Centang yang Akan Di-Crop)",
            default_workspace_root=self.workspace_root,
            on_highlight=self._on_video_highlighted,
        )
        pane.add(self.selector, weight=3)

        right = ttk.Frame(pane, padding=(10, 0, 0, 0))
        pane.add(right, weight=4)

        prev_box = ttk.LabelFrame(right, text="Preview Area Crop (Klik 1 Video di Kiri)", padding=6)
        prev_box.pack(fill="x", pady=(0, 8))

        self.canvas = tk.Canvas(prev_box, width=480, height=256, bg="#111111", highlightthickness=1)
        self.canvas.pack(fill="x", expand=True)
        self.preview_info_var = tk.StringVar(value="Belum ada video dipratinjau.")
        ttk.Label(prev_box, textvariable=self.preview_info_var).pack(anchor="w", pady=(4, 0))

        coord_box = ttk.LabelFrame(right, text="Range Pixel Crop", padding=8)
        coord_box.pack(fill="x", pady=(0, 8))

        grid = ttk.Frame(coord_box)
        grid.pack(fill="x")

        self.x_var = tk.StringVar(value="0")
        self.y_var = tk.StringVar(value="109")
        self.w_var = tk.StringVar(value="1376")
        self.h_var = tk.StringVar(value="626")

        fields = [("X (Kiri)", self.x_var), ("Y (Atas)", self.y_var), ("Width", self.w_var), ("Height", self.h_var)]
        for col_idx, (lbl, var) in enumerate(fields):
            ttk.Label(grid, text=lbl).grid(row=0, column=col_idx, sticky="w", padx=4)
            ent = ttk.Entry(grid, textvariable=var, width=10)
            ent.grid(row=1, column=col_idx, sticky="ew", padx=4, pady=(2, 6))
            var.trace_add("write", lambda *_: self._redraw_crop_rect())
            grid.columnconfigure(col_idx, weight=1)

        preset_row = ttk.Frame(coord_box)
        preset_row.pack(fill="x")
        ttk.Button(preset_row, text="Preset 1376×626 @ (0,109)", command=self._apply_default_crop).pack(
            side="left", padx=(0, 6)
        )
        ttk.Button(preset_row, text="Full Frame Video Aktif", command=self._apply_full_frame).pack(side="left")

        opt_box = ttk.LabelFrame(right, text="Pengaturan Output & Encode (Mode Berurutan 1-per-1)", padding=8)
        opt_box.pack(fill="x", pady=(0, 8))

        self.replace_original_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            opt_box,
            text="Ganti file asli langsung (video lama -> Recycle Bin, tanpa folder Video_Cropped)",
            variable=self.replace_original_var,
            command=self._toggle_output_controls,
        ).pack(anchor="w", pady=(0, 6))

        out_row = ttk.Frame(opt_box)
        out_row.pack(fill="x", pady=(0, 6))
        ttk.Label(out_row, text="Folder Output Terpisah:").pack(side="left", padx=(0, 6))
        default_out = self.workspace_root.parent / "Video_Cropped"
        self.output_dir_var = tk.StringVar(value=str(default_out))
        self.output_entry = ttk.Entry(out_row, textvariable=self.output_dir_var)
        self.output_entry.pack(side="left", fill="x", expand=True, padx=(0, 6))
        self.browse_btn = ttk.Button(out_row, text="Pilih...", command=self._browse_output)
        self.browse_btn.pack(side="right")

        enc_row = ttk.Frame(opt_box)
        enc_row.pack(fill="x", pady=(0, 6))
        ttk.Label(enc_row, text="CRF:").pack(side="left")
        self.crf_var = tk.IntVar(value=20)
        ttk.Spinbox(enc_row, from_=14, to=35, textvariable=self.crf_var, width=5).pack(side="left", padx=(4, 12))

        ttk.Label(enc_row, text="Preset:").pack(side="left")
        self.preset_var = tk.StringVar(value="veryfast")
        ttk.Combobox(
            enc_row,
            textvariable=self.preset_var,
            values=("ultrafast", "veryfast", "fast", "medium", "slow"),
            state="readonly",
            width=10,
        ).pack(side="left", padx=(4, 12))

        self.keep_audio_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(enc_row, text="Pertahankan Audio", variable=self.keep_audio_var).pack(side="left", padx=(0, 10))
        self.overwrite_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(enc_row, text="Timpa jika sudah ada", variable=self.overwrite_var).pack(side="left")

        self._toggle_output_controls()

        action_row = ttk.Frame(right)
        action_row.pack(fill="x", pady=(0, 8))
        self.start_btn = ttk.Button(action_row, text="▶ Mulai Crop Video Terpilih", command=self.start_crop)
        self.start_btn.pack(side="left")

        self.progress_panel = TaskProgressPanel(right, title="Progress & Log Crop")
        self.progress_panel.pack(fill="both", expand=True)

        self.canvas.bind("<Configure>", lambda _e: self._redraw_preview())

    def _toggle_output_controls(self) -> None:
        replace_mode = bool(self.replace_original_var.get())
        state = "disabled" if replace_mode else "normal"
        self.output_entry.config(state=state)
        self.browse_btn.config(state=state)

    def _browse_output(self) -> None:
        folder = filedialog.askdirectory(initialdir=self.output_dir_var.get())
        if folder:
            self.output_dir_var.set(folder)

    def _apply_default_crop(self) -> None:
        self.x_var.set("0")
        self.y_var.set("109")
        self.w_var.set("1376")
        self.h_var.set("626")

    def _apply_full_frame(self) -> None:
        w, h = self._preview_dims
        self.x_var.set("0")
        self.y_var.set("0")
        self.w_var.set(str(w))
        self.h_var.set(str(h))

    def _on_video_highlighted(self, path: Path) -> None:
        def _load():
            try:
                info = probe_video(path)
                img = grab_preview_frame(path, min(1.0, info.duration * 0.25))
                self.after(0, lambda: self._set_preview(path, info.width, info.height, info.duration, img))
            except Exception as exc:
                self.after(0, lambda: self.preview_info_var.set(f"Gagal memuat preview: {exc}"))

        threading.Thread(target=_load, daemon=True).start()

    def _set_preview(self, path: Path, w: int, h: int, dur: float, img: Image.Image) -> None:
        self._preview_pil = img
        self._preview_dims = (w, h)
        self.preview_info_var.set(f"{path.name} — {w}×{h} px | Durasi {dur:.1f} dtk")
        self._redraw_preview()

    def _redraw_preview(self) -> None:
        self.canvas.delete("all")
        if self._preview_pil is None:
            return
        cw = max(100, self.canvas.winfo_width())
        ch = max(100, self.canvas.winfo_height())
        vw, vh = self._preview_dims

        scale = min(cw / max(1, vw), ch / max(1, vh))
        dw = max(2, int(vw * scale))
        dh = max(2, int(vh * scale))
        ox = (cw - dw) // 2
        oy = (ch - dh) // 2

        resized = self._preview_pil.resize((dw, dh), Image.Resampling.BILINEAR)
        self._preview_tk = ImageTk.PhotoImage(resized)
        self.canvas.create_image(ox, oy, anchor="nw", image=self._preview_tk, tags="img")
        self._draw_rect(ox, oy, scale, vw, vh)

    def _redraw_crop_rect(self) -> None:
        if self._preview_pil is None:
            return
        self.canvas.delete("crop_box")
        cw = max(100, self.canvas.winfo_width())
        ch = max(100, self.canvas.winfo_height())
        vw, vh = self._preview_dims
        scale = min(cw / max(1, vw), ch / max(1, vh))
        dw = max(2, int(vw * scale))
        dh = max(2, int(vh * scale))
        ox = (cw - dw) // 2
        oy = (ch - dh) // 2
        self._draw_rect(ox, oy, scale, vw, vh)

    def _draw_rect(self, ox: int, oy: int, scale: float, vw: int, vh: int) -> None:
        try:
            x = max(0, int(self.x_var.get() or 0))
            y = max(0, int(self.y_var.get() or 0))
            w = max(2, int(self.w_var.get() or 0))
            h = max(2, int(self.h_var.get() or 0))
        except ValueError:
            return

        x2 = min(vw, x + w)
        y2 = min(vh, y + h)
        rx1 = ox + x * scale
        ry1 = oy + y * scale
        rx2 = ox + x2 * scale
        ry2 = oy + y2 * scale

        self.canvas.create_rectangle(rx1, ry1, rx2, ry2, outline="#38bdf8", width=2, tags="crop_box")

    def start_crop(self) -> None:
        if self._worker and self._worker.is_alive():
            return
        files = self.selector.get_checked_files()
        if not files:
            messagebox.showwarning("Belum Ada Video", "Centang minimal 1 video di daftar sebelah kiri.")
            return

        try:
            x = int(self.x_var.get())
            y = int(self.y_var.get())
            w = int(self.w_var.get())
            h = int(self.h_var.get())
        except ValueError:
            messagebox.showerror("Input Tidak Valid", "Nilai X, Y, Width, dan Height harus berupa angka bulat.")
            return

        if w < 2 or h < 2:
            messagebox.showerror("Ukuran Tidak Valid", "Lebar dan tinggi crop minimal 2 piksel.")
            return

        replace_original = bool(self.replace_original_var.get())
        output_root = None if replace_original else Path(self.output_dir_var.get().strip())
        crf = int(self.crf_var.get())
        preset = self.preset_var.get()
        keep_audio = bool(self.keep_audio_var.get())
        overwrite = bool(self.overwrite_var.get())

        self.start_btn.config(state="disabled")
        self.set_busy(True)
        self.progress_panel.clear_log()
        self.progress_panel.begin(f"Menyiapkan crop {len(files)} video...")

        def _worker():
            try:
                results = batch_crop_videos(
                    files,
                    source_root=self.selector.source_root,
                    output_root=output_root,
                    x=x,
                    y=y,
                    width=w,
                    height=h,
                    crf=crf,
                    preset=preset,
                    keep_audio=keep_audio,
                    overwrite=overwrite,
                    replace_original=replace_original,
                    cancel_event=self.progress_panel.cancel_event,
                    on_item_progress=lambda idx, total, src, sec, dur: self.after(
                        0,
                        lambda i=idx, t=total, s=src, sc=sec, d=dur: self.progress_panel.set_progress(
                            ((i - 1) + (sc / max(0.1, d))) / t * 100.0,
                            f"[{i}/{t}] Cropping {s.name} ({sc:.1f}/{d:.1f} dtk)",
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
                self.after(0, lambda: self.progress_panel.append_log(str(exc)))
                self.after(0, lambda: self.progress_panel.finish("Dibatalkan oleh pengguna."))
            except Exception as exc:
                self.after(0, lambda: self.progress_panel.append_log(f"[ERROR] {exc}"))
                self.after(0, lambda: self.progress_panel.finish("Terjadi kesalahan."))
            finally:
                self.after(0, lambda: self.start_btn.config(state="normal"))
                self.after(0, lambda: self.set_busy(False))

        self._worker = threading.Thread(target=_worker, daemon=True)
        self._worker.start()
