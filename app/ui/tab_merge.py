"""Tab 3: MP4 Video Merger using PyAV (remux or re-encode without external FFmpeg)."""

from __future__ import annotations

import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Callable

from tkinterdnd2 import DND_FILES

from core.merger import analyze_merge, merge_videos
from core.video_io import CancelledError, probe_video, scan_videos
from .widgets import TaskProgressPanel, parse_dnd_paths


class MergeTab(ttk.Frame):
    """GUI tab for ordering and merging MP4 clips via PyAV."""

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
        self.clips: list[tuple[Path, object]] = []
        self._worker: threading.Thread | None = None

        self._build_ui()

    def _build_ui(self) -> None:
        top = ttk.Frame(self)
        top.pack(fill="x", pady=(0, 8))
        ttk.Button(top, text="+ Tambah Video", command=self.add_files).pack(side="left", padx=(0, 4))
        ttk.Button(top, text="+ Dari Folder", command=self.add_folder).pack(side="left", padx=(0, 12))
        ttk.Button(top, text="▲ Naik", command=lambda: self.move_selected(-1)).pack(side="left", padx=(0, 4))
        ttk.Button(top, text="▼ Turun", command=lambda: self.move_selected(1)).pack(side="left", padx=(0, 4))
        ttk.Button(top, text="Hapus Terpilih", command=self.remove_selected).pack(side="left", padx=(0, 4))
        ttk.Button(top, text="Kosongkan", command=self.clear_queue).pack(side="right")

        queue_frame = ttk.LabelFrame(self, text="Antrean Gabung Video (Bisa Drag & Drop)", padding=6)
        queue_frame.pack(fill="both", expand=True, pady=(0, 8))

        cols = ("idx", "name", "res", "dur", "fps", "codec", "audio")
        self.tree = ttk.Treeview(queue_frame, columns=cols, show="headings", selectmode="browse", height=8)
        self.tree.heading("idx", text="#")
        self.tree.heading("name", text="Nama File")
        self.tree.heading("res", text="Resolusi")
        self.tree.heading("dur", text="Durasi")
        self.tree.heading("fps", text="FPS")
        self.tree.heading("codec", text="Codec")
        self.tree.heading("audio", text="Audio")

        self.tree.column("idx", width=36, anchor="center", stretch=False)
        self.tree.column("name", width=320, anchor="w")
        self.tree.column("res", width=100, anchor="center")
        self.tree.column("dur", width=80, anchor="e")
        self.tree.column("fps", width=70, anchor="e")
        self.tree.column("codec", width=80, anchor="center")
        self.tree.column("audio", width=110, anchor="center")

        ysb = ttk.Scrollbar(queue_frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=ysb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        ysb.pack(side="right", fill="y")

        self.tree.drop_target_register(DND_FILES)
        self.tree.dnd_bind("<<Drop>>", self._on_drop)

        self.compat_var = tk.StringVar(value="Tambahkan minimal 2 video ke antrean untuk analisis otomatis.")
        ttk.Label(self, textvariable=self.compat_var, foreground="#1d4ed8").pack(fill="x", pady=(0, 8))

        opt_box = ttk.LabelFrame(self, text="Pengaturan Merge & Render PyAV", padding=8)
        opt_box.pack(fill="x", pady=(0, 8))

        row1 = ttk.Frame(opt_box)
        row1.pack(fill="x", pady=(0, 6))
        ttk.Label(row1, text="File Output:").pack(side="left", padx=(0, 6))
        default_out = self.workspace_root.parent / "merged_output.mp4"
        self.output_file_var = tk.StringVar(value=str(default_out))
        ttk.Entry(row1, textvariable=self.output_file_var).pack(side="left", fill="x", expand=True, padx=(0, 6))
        ttk.Button(row1, text="Simpan Sebagai...", command=self._browse_output).pack(side="right")

        row2 = ttk.Frame(opt_box)
        row2.pack(fill="x")
        ttk.Label(row2, text="Mode:").pack(side="left")
        self.mode_var = tk.StringVar(value="auto")
        ttk.Combobox(
            row2,
            textvariable=self.mode_var,
            values=("auto", "remux", "reencode"),
            state="readonly",
            width=10,
        ).pack(side="left", padx=(4, 12))

        ttk.Label(row2, text="Resolusi (Re-encode):").pack(side="left")
        self.res_var = tk.StringVar(value="Ikuti Klip #1")
        ttk.Combobox(
            row2,
            textvariable=self.res_var,
            values=("Ikuti Klip #1", "1920x1080", "1376x626", "1280x720", "854x480"),
            state="readonly",
            width=14,
        ).pack(side="left", padx=(4, 12))

        ttk.Label(row2, text="CRF:").pack(side="left")
        self.crf_var = tk.IntVar(value=20)
        ttk.Spinbox(row2, from_=14, to=35, textvariable=self.crf_var, width=5).pack(side="left", padx=(4, 12))

        ttk.Label(row2, text="Preset:").pack(side="left")
        self.preset_var = tk.StringVar(value="veryfast")
        ttk.Combobox(
            row2,
            textvariable=self.preset_var,
            values=("ultrafast", "veryfast", "fast", "medium"),
            state="readonly",
            width=10,
        ).pack(side="left", padx=(4, 12))

        self.start_btn = ttk.Button(self, text="▶ Gabung & Render Video (PyAV)", command=self.start_merge)
        self.start_btn.pack(anchor="w", pady=(0, 8))

        self.progress_panel = TaskProgressPanel(self, title="Progress & Log Merge")
        self.progress_panel.pack(fill="both", expand=True)

    def _on_drop(self, event) -> None:
        self._append_paths(parse_dnd_paths(event.data))

    def add_files(self) -> None:
        selected = filedialog.askopenfilenames(
            initialdir=str(self.workspace_root),
            filetypes=[("Video files", "*.mp4 *.mkv *.mov *.webm *.avi *.m4v"), ("All files", "*.*")],
        )
        if selected:
            self._append_paths([Path(s) for s in selected])

    def add_folder(self) -> None:
        folder = filedialog.askdirectory(initialdir=str(self.workspace_root))
        if folder:
            self._append_paths([Path(folder)])

    def _append_paths(self, paths: list[Path]) -> None:
        found = scan_videos(paths)
        for f in found:
            try:
                info = probe_video(f)
                self.clips.append((f, info))
            except Exception as exc:
                self.progress_panel.append_log(f"Gagal membaca {f.name}: {exc}")
        self._refresh()

    def move_selected(self, delta: int) -> None:
        sel = self.tree.selection()
        if not sel:
            return
        idx = int(sel[0])
        new_idx = idx + delta
        if 0 <= new_idx < len(self.clips):
            self.clips[idx], self.clips[new_idx] = self.clips[new_idx], self.clips[idx]
            self._refresh()
            self.tree.selection_set(str(new_idx))

    def remove_selected(self) -> None:
        sel = self.tree.selection()
        if not sel:
            return
        idx = int(sel[0])
        self.clips.pop(idx)
        self._refresh()

    def clear_queue(self) -> None:
        self.clips.clear()
        self._refresh()

    def _refresh(self) -> None:
        self.tree.delete(*self.tree.get_children())
        for idx, (path, info) in enumerate(self.clips):
            self.tree.insert(
                "",
                "end",
                iid=str(idx),
                values=(
                    idx + 1,
                    path.name,
                    f"{info.width}×{info.height}",
                    f"{info.duration:.2f}s",
                    f"{info.fps:.2f}",
                    info.video_codec,
                    info.audio_codec if info.has_audio else "Tanpa Audio",
                ),
            )

        if len(self.clips) < 2:
            self.compat_var.set("Tambahkan minimal 2 video ke antrean untuk analisis otomatis.")
            return

        try:
            analysis = analyze_merge([c[0] for c in self.clips])
            if analysis.can_remux:
                self.compat_var.set(
                    f"✓ Semua {len(self.clips)} klip cocok! Mode Auto memakai Fast Remux (instan tanpa re-encode, total {analysis.total_duration:.1f} dtk)."
                )
            else:
                self.compat_var.set(
                    f"⚠ Spesifikasi berbeda ({'; '.join(analysis.reasons)}). Mode Auto akan memakai Re-encode PyAV."
                )
        except Exception as exc:
            self.compat_var.set(f"Gagal analisis: {exc}")

    def _browse_output(self) -> None:
        out = filedialog.asksaveasfilename(
            defaultextension=".mp4",
            initialfile="merged_output.mp4",
            filetypes=[("MP4 Video", "*.mp4")],
        )
        if out:
            self.output_file_var.set(out)

    def start_merge(self) -> None:
        if self._worker and self._worker.is_alive():
            return
        if len(self.clips) < 2:
            messagebox.showwarning("Kurang Klip", "Tambahkan minimal 2 video ke antrean Merge.")
            return

        dst = Path(self.output_file_var.get().strip())
        res_txt = self.res_var.get()
        tw, th = None, None
        if "x" in res_txt:
            parts = res_txt.split("x")
            tw, th = int(parts[0]), int(parts[1])

        mode = self.mode_var.get()
        crf = int(self.crf_var.get())
        preset = self.preset_var.get()
        paths = [c[0] for c in self.clips]

        self.start_btn.config(state="disabled")
        self.set_busy(True)
        self.progress_panel.clear_log()
        self.progress_panel.begin(f"Menggabungkan {len(paths)} video...")

        def _worker():
            try:
                used_mode = merge_videos(
                    paths,
                    dst,
                    mode=mode,
                    target_width=tw,
                    target_height=th,
                    crf=crf,
                    preset=preset,
                    cancel_event=self.progress_panel.cancel_event,
                    on_progress=lambda cur, tot: self.after(
                        0,
                        lambda: self.progress_panel.set_progress(
                            (cur / max(0.1, tot)) * 100.0,
                            f"Merender ({cur:.1f}/{tot:.1f} dtk)...",
                        ),
                    ),
                    on_log=lambda line: self.after(0, lambda l=line: self.progress_panel.append_log(l)),
                )
                size_mb = dst.stat().st_size / (1024 * 1024)
                msg = f"Selesai ({used_mode})! Output: {dst.name} ({size_mb:.2f} MB)"
                self.after(0, lambda: self.progress_panel.append_log(msg))
                self.after(0, lambda: self.progress_panel.finish(msg))
            except CancelledError as exc:
                self.after(0, lambda: self.progress_panel.append_log(str(exc)))
                self.after(0, lambda: self.progress_panel.finish("Dibatalkan oleh pengguna."))
            except Exception as exc:
                self.after(0, lambda: self.progress_panel.append_log(f"[ERROR] {exc}"))
                self.after(0, lambda: self.progress_panel.finish("Gagal menggabungkan video."))
            finally:
                self.after(0, lambda: self.start_btn.config(state="normal"))
                self.after(0, lambda: self.set_busy(False))

        self._worker = threading.Thread(target=_worker, daemon=True)
        self._worker.start()
