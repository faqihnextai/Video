"""Tab 5: JSON Comments Automation (Auto-detect sensitive regions + time ranges)."""

from __future__ import annotations

import json
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk
from typing import Callable

from openpyxl import load_workbook
from PIL import Image, ImageTk

from core.blur_detector import (
    DEFAULT_SENSITIVE_KEYWORDS,
    DetectionConfig,
    analyze_video_blur,
    payload_to_json,
)
from core.metadata import read_mp4_metadata, write_mp4_metadata
from core.video_io import CancelledError, check_cancelled, grab_preview_frame, probe_video
from .widgets import FileSelectorPanel, TaskProgressPanel


class BlurAutomationTab(ttk.Frame):
    """GUI tab for automated OCR/UI-panel/template blur JSON generation into MP4 comment metadata."""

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

        self.active_video: Path | None = None
        self.active_duration: float = 1.0
        self.active_dims: tuple[int, int] = (1376, 626)
        self.current_payload: dict = {"baseWidth": 1376, "baseHeight": 626, "duration": 0.0, "regions": []}

        self.custom_keywords: list[str] = list(DEFAULT_SENSITIVE_KEYWORDS)
        self.template_paths: list[Path] = []

        self._preview_pil: Image.Image | None = None
        self._preview_tk: ImageTk.PhotoImage | None = None
        self._fit_box: tuple[int, int, float, int, int] = (0, 0, 1.0, 480, 240)
        self._drag_start: tuple[int, int] | None = None
        self._worker: threading.Thread | None = None
        self._seek_job: str | None = None

        self._build_ui()

    def _build_ui(self) -> None:
        pane = ttk.PanedWindow(self, orient="horizontal")
        pane.pack(fill="both", expand=True)

        self.selector = FileSelectorPanel(
            pane,
            title="Pilih Video (Klik untuk Preview / Centang untuk Batch)",
            default_workspace_root=self.workspace_root,
            on_highlight=self._on_video_selected,
        )
        pane.add(self.selector, weight=2)

        right = ttk.Frame(pane, padding=(10, 0, 0, 0))
        pane.add(right, weight=5)

        # 1. Visual Preview + Timeline
        prev_box = ttk.LabelFrame(
            right,
            text="Preview Frame & Kotak Blur (Tarik di Atas Video untuk Tambah Kotak Manual)",
            padding=6,
        )
        prev_box.pack(fill="x", pady=(0, 6))

        self.canvas = tk.Canvas(prev_box, width=560, height=220, bg="#111111", highlightthickness=1)
        self.canvas.pack(fill="x", expand=True)

        tl_row = ttk.Frame(prev_box)
        tl_row.pack(fill="x", pady=(4, 0))
        ttk.Label(tl_row, text="Waktu:").pack(side="left")
        self.time_var = tk.DoubleVar(value=0.0)
        self.timeline_scale = ttk.Scale(
            tl_row,
            from_=0.0,
            to=1.0,
            variable=self.time_var,
            command=self._on_timeline_slide,
        )
        self.timeline_scale.pack(side="left", fill="x", expand=True, padx=8)
        self.time_label_var = tk.StringVar(value="0.0s / 0.0s")
        ttk.Label(tl_row, textvariable=self.time_label_var, width=16).pack(side="right")

        # 2. Automation Settings
        cfg_box = ttk.LabelFrame(right, text="Pengaturan Deteksi Otomatis (ML OCR + SIMRS Panel + Gambar)", padding=8)
        cfg_box.pack(fill="x", pady=(0, 6))

        row1 = ttk.Frame(cfg_box)
        row1.pack(fill="x", pady=(0, 4))
        ttk.Label(row1, text="Engine OCR:").pack(side="left")
        self.engine_var = tk.StringVar(value="Cepat (Windows OCR)")
        ttk.Combobox(
            row1,
            textvariable=self.engine_var,
            values=("Cepat (Windows OCR)", "Akurat (RapidOCR ML)", "Tanpa OCR (Panel/Gambar Saja)"),
            state="readonly",
            width=26,
        ).pack(side="left", padx=(4, 12))

        ttk.Label(row1, text="Interval Sample (dtk):").pack(side="left")
        self.interval_var = tk.DoubleVar(value=1.0)
        ttk.Combobox(
            row1,
            textvariable=self.interval_var,
            values=(0.5, 1.0, 1.5, 2.0, 3.0),
            state="readonly",
            width=6,
        ).pack(side="left", padx=(4, 12))

        ttk.Button(row1, text="Atur Kata Kunci...", command=self._edit_keywords).pack(side="left", padx=(0, 6))
        ttk.Button(row1, text="+ Gambar Referensi...", command=self._add_template_images).pack(side="left")

        row2 = ttk.Frame(cfg_box)
        row2.pack(fill="x")
        self.chk_panels = tk.BooleanVar(value=True)
        self.chk_keywords = tk.BooleanVar(value=True)
        self.chk_regex = tk.BooleanVar(value=True)
        self.chk_right_panel = tk.BooleanVar(value=True)
        ttk.Checkbutton(row2, text="Auto Panel SIMRS", variable=self.chk_panels).pack(side="left", padx=(0, 10))
        ttk.Checkbutton(row2, text="Sertakan Panel Kanan", variable=self.chk_right_panel).pack(side="left", padx=(0, 10))
        ttk.Checkbutton(row2, text="Deteksi Kata Kunci OCR", variable=self.chk_keywords).pack(side="left", padx=(0, 10))
        ttk.Checkbutton(row2, text="Pola RM/NIK/Tgl/Dokter", variable=self.chk_regex).pack(side="left")

        self.template_info_var = tk.StringVar(value="Gambar template: 0 | Kata kunci aktif: 15")
        ttk.Label(cfg_box, textvariable=self.template_info_var, foreground="#555555").pack(anchor="w", pady=(4, 0))

        # 3. Action Buttons
        act_row = ttk.Frame(right)
        act_row.pack(fill="x", pady=(0, 6))
        self.scan_one_btn = ttk.Button(act_row, text="▶ Scan Video Aktif (Preview)", command=self.scan_active_video)
        self.scan_one_btn.pack(side="left", padx=(0, 6))
        self.batch_btn = ttk.Button(
            act_row,
            text="⚡ Batch Auto-Scan & Simpan ke MP4 Terpilih",
            command=self.run_batch_automation,
        )
        self.batch_btn.pack(side="left", padx=(0, 6))
        ttk.Button(act_row, text="💾 Simpan Hasil ke MP4 Aktif", command=self.save_active_to_mp4).pack(
            side="left", padx=(0, 6)
        )
        ttk.Button(act_row, text="📊 Simpan ke metadata_video.xlsx", command=self.save_active_to_excel).pack(
            side="left"
        )

        # Pack progress panel & buttons from bottom up before expandable region table
        self.progress_panel = TaskProgressPanel(right, title="Progress & Log Otomatisasi")
        self.progress_panel.pack(side="bottom", fill="x")

        reg_btns = ttk.Frame(right)
        reg_btns.pack(side="bottom", fill="x", pady=(0, 6))
        ttk.Button(reg_btns, text="Hapus Region Terpilih", command=self._delete_selected_regions).pack(
            side="left", padx=(0, 6)
        )
        ttk.Button(reg_btns, text="Set Full Durasi (0 - End)", command=self._make_full_duration).pack(
            side="left", padx=(0, 6)
        )
        ttk.Button(reg_btns, text="Salin JSON", command=self._copy_json).pack(side="left", padx=(0, 6))
        ttk.Button(reg_btns, text="Kosongkan Region", command=self._clear_regions).pack(side="right")

        # 4. Detected Regions Table
        reg_box = ttk.LabelFrame(right, text="Daftar Region Blur (JSON comment)", padding=6)
        reg_box.pack(fill="both", expand=True, pady=(0, 6))

        cols = ("label", "x", "y", "w", "h", "start", "end", "source")
        self.reg_tree = ttk.Treeview(reg_box, columns=cols, show="headings", height=5, selectmode="extended")
        widths = {"label": 150, "x": 55, "y": 55, "w": 55, "h": 55, "start": 65, "end": 65, "source": 90}
        for c in cols:
            self.reg_tree.heading(c, text=c.upper())
            self.reg_tree.column(c, width=widths[c], anchor="w" if c in {"label", "source"} else "center")

        ysb = ttk.Scrollbar(reg_box, orient="vertical", command=self.reg_tree.yview)
        self.reg_tree.configure(yscrollcommand=ysb.set)
        self.reg_tree.pack(side="left", fill="both", expand=True)
        ysb.pack(side="right", fill="y")

        # Canvas bindings for live drawing & resizing
        self.canvas.bind("<Configure>", lambda _e: self._redraw_canvas())
        self.canvas.bind("<ButtonPress-1>", self._on_canvas_press)
        self.canvas.bind("<B1-Motion>", self._on_canvas_drag)
        self.canvas.bind("<ButtonRelease-1>", self._on_canvas_release)

    def _build_detection_config(self) -> DetectionConfig:
        eng_label = self.engine_var.get()
        if "RapidOCR" in eng_label:
            engine = "rapidocr"
        elif "Tanpa OCR" in eng_label:
            engine = "none"
        else:
            engine = "winrt"

        return DetectionConfig(
            ocr_engine=engine,
            sample_interval=float(self.interval_var.get()),
            detect_simrs_panels=bool(self.chk_panels.get()),
            include_right_panel=bool(self.chk_right_panel.get()),
            detect_keywords=bool(self.chk_keywords.get()),
            detect_regex=bool(self.chk_regex.get()),
            keywords=list(self.custom_keywords),
            template_paths=list(self.template_paths),
        )

    def _edit_keywords(self) -> None:
        current = ", ".join(self.custom_keywords)
        val = simpledialog.askstring(
            "Kata Kunci Sensitif OCR",
            "Masukkan kata kunci dipisahkan koma (tidak peka huruf besar/kecil):",
            initialvalue=current,
            parent=self,
        )
        if val is not None:
            self.custom_keywords = [k.strip() for k in val.split(",") if k.strip()]
            self._update_cfg_info()

    def _add_template_images(self) -> None:
        files = filedialog.askopenfilenames(
            title="Pilih Gambar Referensi (Logo / Avatar / Bagian UI)",
            filetypes=[("Image files", "*.png *.jpg *.jpeg *.bmp"), ("All files", "*.*")],
        )
        if files:
            self.template_paths = [Path(f) for f in files]
            self._update_cfg_info()

    def _update_cfg_info(self) -> None:
        self.template_info_var.set(
            f"Gambar template: {len(self.template_paths)} | Kata kunci aktif: {len(self.custom_keywords)}"
        )

    def _on_video_selected(self, path: Path) -> None:
        self.active_video = path

        def _load():
            try:
                info = probe_video(path)
                img = grab_preview_frame(path, 0.5)
                existing_comment = ""
                try:
                    existing_comment = read_mp4_metadata(path).get("comment", "")
                except Exception:
                    pass
                self.after(0, lambda: self._apply_loaded_video(path, info, img, existing_comment))
            except Exception as exc:
                self.after(0, lambda m=str(exc): self.progress_panel.append_log(f"Gagal memuat {path.name}: {m}"))

        threading.Thread(target=_load, daemon=True).start()

    def _apply_loaded_video(self, path: Path, info, img: Image.Image, existing_comment: str) -> None:
        self.active_duration = max(0.1, info.duration)
        self.active_dims = (info.width, info.height)
        self._preview_pil = img
        self.timeline_scale.configure(from_=0.0, to=self.active_duration)
        self.time_var.set(0.5 if self.active_duration > 1.0 else 0.0)
        self.time_label_var.set(f"{self.time_var.get():.1f}s / {self.active_duration:.1f}s")

        loaded_payload = None
        if existing_comment.strip().startswith("{"):
            try:
                parsed = json.loads(existing_comment)
                if isinstance(parsed.get("regions"), list):
                    loaded_payload = parsed
            except json.JSONDecodeError:
                pass

        self.current_payload = loaded_payload or {
            "baseWidth": info.width,
            "baseHeight": info.height,
            "duration": round(info.duration, 2),
            "regions": [],
        }
        self._refresh_region_table()
        self._redraw_canvas()

    def _on_timeline_slide(self, _val: str) -> None:
        if not self.active_video:
            return
        t = float(self.time_var.get())
        self.time_label_var.set(f"{t:.1f}s / {self.active_duration:.1f}s")
        self._redraw_overlays_only()

        if self._seek_job is not None:
            self.after_cancel(self._seek_job)
        self._seek_job = self.after(140, lambda ts=t, vp=self.active_video: self._load_frame_at(vp, ts))

    def _load_frame_at(self, video_path: Path, ts: float) -> None:
        def _grab():
            try:
                img = grab_preview_frame(video_path, ts)
                if self.active_video == video_path:
                    self.after(0, lambda: self._set_preview_image(img))
            except Exception:
                pass

        threading.Thread(target=_grab, daemon=True).start()

    def _set_preview_image(self, img: Image.Image) -> None:
        self._preview_pil = img
        self._redraw_canvas()

    def _compute_fit(self) -> tuple[int, int, float, int, int]:
        cw = max(120, self.canvas.winfo_width())
        ch = max(120, self.canvas.winfo_height())
        vw, vh = self.active_dims
        scale = min(cw / max(1, vw), ch / max(1, vh))
        dw = max(2, int(vw * scale))
        dh = max(2, int(vh * scale))
        ox = (cw - dw) // 2
        oy = (ch - dh) // 2
        self._fit_box = (ox, oy, scale, dw, dh)
        return self._fit_box

    def _redraw_canvas(self) -> None:
        self.canvas.delete("all")
        if self._preview_pil is None:
            return
        ox, oy, _scale, dw, dh = self._compute_fit()
        resized = self._preview_pil.resize((dw, dh), Image.Resampling.BILINEAR)
        self._preview_tk = ImageTk.PhotoImage(resized)
        self.canvas.create_image(ox, oy, anchor="nw", image=self._preview_tk, tags="img")
        self._redraw_overlays_only()

    def _redraw_overlays_only(self) -> None:
        self.canvas.delete("blur_box")
        if self._preview_pil is None:
            return
        ox, oy, scale, _dw, _dh = self._compute_fit()
        cur_t = float(self.time_var.get())
        colors = {"simrs_panel": "#ef4444", "simrs_table": "#f59e0b", "ocr": "#38bdf8", "template": "#a855f7", "manual": "#22c55e"}

        for reg in self.current_payload.get("regions", []):
            if reg["start"] <= cur_t <= reg["end"] + 0.05:
                x1 = ox + reg["x"] * scale
                y1 = oy + reg["y"] * scale
                x2 = ox + (reg["x"] + reg["w"]) * scale
                y2 = oy + (reg["y"] + reg["h"]) * scale
                col = colors.get(reg.get("source", ""), "#ef4444")
                self.canvas.create_rectangle(x1, y1, x2, y2, outline=col, width=2, tags="blur_box")

    def _on_canvas_press(self, event) -> None:
        if not self.active_video:
            return
        self._drag_start = (event.x, event.y)

    def _on_canvas_drag(self, event) -> None:
        if not self._drag_start:
            return
        self.canvas.delete("drag_rect")
        self.canvas.create_rectangle(
            self._drag_start[0],
            self._drag_start[1],
            event.x,
            event.y,
            outline="#22c55e",
            width=2,
            dash=(4, 2),
            tags="drag_rect",
        )

    def _on_canvas_release(self, event) -> None:
        self.canvas.delete("drag_rect")
        if not self._drag_start or not self.active_video:
            return
        x0, y0 = self._drag_start
        self._drag_start = None
        if abs(event.x - x0) < 8 or abs(event.y - y0) < 8:
            return

        ox, oy, scale, _dw, _dh = self._fit_box
        vw, vh = self.active_dims
        px1 = max(0, min(vw - 2, int((min(x0, event.x) - ox) / scale)))
        py1 = max(0, min(vh - 2, int((min(y0, event.y) - oy) / scale)))
        px2 = max(px1 + 4, min(vw, int((max(x0, event.x) - ox) / scale)))
        py2 = max(py1 + 4, min(vh, int((max(y0, event.y) - oy) / scale)))

        self.current_payload["regions"].append({
            "label": "manual",
            "x": px1,
            "y": py1,
            "w": px2 - px1,
            "h": py2 - py1,
            "start": 0.0,
            "end": round(self.active_duration, 2),
            "source": "manual",
        })
        self._refresh_region_table()
        self._redraw_overlays_only()

    def _refresh_region_table(self) -> None:
        self.reg_tree.delete(*self.reg_tree.get_children())
        for idx, reg in enumerate(self.current_payload.get("regions", [])):
            self.reg_tree.insert(
                "",
                "end",
                iid=str(idx),
                values=(
                    reg["label"],
                    reg["x"],
                    reg["y"],
                    reg["w"],
                    reg["h"],
                    reg["start"],
                    reg["end"],
                    reg.get("source", "auto"),
                ),
            )

    def _delete_selected_regions(self) -> None:
        sel = sorted((int(i) for i in self.reg_tree.selection()), reverse=True)
        for idx in sel:
            if 0 <= idx < len(self.current_payload["regions"]):
                self.current_payload["regions"].pop(idx)
        self._refresh_region_table()
        self._redraw_overlays_only()

    def _make_full_duration(self) -> None:
        sel = [int(i) for i in self.reg_tree.selection()]
        if not sel:
            return
        for idx in sel:
            if 0 <= idx < len(self.current_payload["regions"]):
                self.current_payload["regions"][idx]["start"] = 0.0
                self.current_payload["regions"][idx]["end"] = round(self.active_duration, 2)
        self._refresh_region_table()
        self._redraw_overlays_only()

    def _clear_regions(self) -> None:
        self.current_payload["regions"] = []
        self._refresh_region_table()
        self._redraw_overlays_only()

    def _copy_json(self) -> None:
        txt = payload_to_json(self.current_payload)
        self.clipboard_clear()
        self.clipboard_append(txt)
        messagebox.showinfo("Disalin", f"JSON ({len(self.current_payload['regions'])} region) disalin ke clipboard.")

    def scan_active_video(self) -> None:
        if self._worker and self._worker.is_alive():
            return
        if not self.active_video:
            messagebox.showwarning("Pilih Video", "Klik salah satu video pada daftar di sebelah kiri terlebih dahulu.")
            return

        target = self.active_video
        cfg = self._build_detection_config()
        self._set_running(True, f"Mendeteksi area blur pada {target.name}...")

        def _worker():
            try:
                payload = analyze_video_blur(
                    target,
                    cfg,
                    cancel_event=self.progress_panel.cancel_event,
                    on_progress=lambda cur, tot: self.after(
                        0,
                        lambda c=cur, t=tot: self.progress_panel.set_progress(
                            (c / max(0.1, t)) * 100.0,
                            f"Scanning {target.name} ({c:.1f}/{t:.1f} dtk)",
                        ),
                    ),
                    on_log=lambda line: self.after(0, lambda l=line: self.progress_panel.append_log(l)),
                )
                self.after(0, lambda p=payload: self._on_scan_finished(p))
            except CancelledError as exc:
                self.after(0, lambda m=str(exc): self.progress_panel.append_log(m))
                self.after(0, lambda: self.progress_panel.finish("Scan dibatalkan."))
            except Exception as exc:
                self.after(0, lambda m=str(exc): self.progress_panel.append_log(f"[ERROR] {m}"))
                self.after(0, lambda: self.progress_panel.finish("Gagal melakukan scan."))
            finally:
                self.after(0, lambda: self._set_running(False))

        self._worker = threading.Thread(target=_worker, daemon=True)
        self._worker.start()

    def _on_scan_finished(self, payload: dict) -> None:
        self.current_payload = payload
        self._refresh_region_table()
        self._redraw_overlays_only()
        self.progress_panel.finish(f"Selesai! Terdeteksi {len(payload.get('regions', []))} region blur.")

    def save_active_to_mp4(self) -> None:
        if not self.active_video:
            messagebox.showwarning("Kosong", "Belum ada video aktif.")
            return
        json_str = payload_to_json(self.current_payload)
        write_mp4_metadata(self.active_video, {"comment": json_str}, clear_existing=False)
        self.progress_panel.append_log(f"Disimpan ke comment MP4: {self.active_video.name}")
        messagebox.showinfo("Tersimpan", f"JSON blur berhasil ditulis ke tag comment:\n{self.active_video.name}")

    def save_active_to_excel(self) -> None:
        if not self.active_video:
            messagebox.showwarning("Kosong", "Belum ada video aktif.")
            return
        xlsx = self.workspace_root / "metadata_video.xlsx"
        if not xlsx.is_file():
            picked = filedialog.askopenfilename(filetypes=[("Excel Workbook", "*.xlsx")])
            if not picked:
                return
            xlsx = Path(picked)

        try:
            updated, saved_path, used_fallback = self._write_comments_to_excel(
                xlsx,
                {self.active_video.resolve(): payload_to_json(self.current_payload)},
            )
            if used_fallback:
                messagebox.showwarning(
                    "Excel Utama Terkunci",
                    f"File {xlsx.name} sedang dibuka di Excel sehingga terkunci.\n\n"
                    f"Hasil ({updated} baris) disimpan ke file salinan:\n{saved_path.name}",
                )
            else:
                messagebox.showinfo("Excel Diperbarui", f"{updated} baris di {saved_path.name} berhasil diperbarui.")
        except Exception as exc:
            messagebox.showerror("Gagal Simpan Excel", str(exc))

    def _write_comments_to_excel(self, xlsx_path: Path, mapping: dict[Path, str]) -> tuple[int, Path, bool]:
        wb = load_workbook(str(xlsx_path))
        ws = wb.active
        assert ws is not None
        headers = [str(c.value).strip().lower() if c.value is not None else "" for c in ws[1]]
        col_idx = {name: i + 1 for i, name in enumerate(headers)}
        if "file_path" not in col_idx or "comment" not in col_idx:
            raise ValueError("Kolom file_path / comment tidak ditemukan pada Excel.")

        updated = 0
        for row_num in range(2, ws.max_row + 1):
            raw_fp = str(ws.cell(row=row_num, column=col_idx["file_path"]).value or "").strip()
            if not raw_fp:
                continue
            cand = Path(raw_fp)
            if not cand.is_absolute():
                cand = (self.workspace_root / raw_fp).resolve()
            else:
                cand = cand.resolve()
            if cand in mapping:
                ws.cell(row=row_num, column=col_idx["comment"]).value = mapping[cand]
                updated += 1

        try:
            wb.save(str(xlsx_path))
            return updated, xlsx_path, False
        except PermissionError:
            fallback = xlsx_path.with_name(f"{xlsx_path.stem}_blur{xlsx_path.suffix}")
            wb.save(str(fallback))
            return updated, fallback, True

    def run_batch_automation(self) -> None:
        if self._worker and self._worker.is_alive():
            return
        files = [f for f in self.selector.get_checked_files() if f.suffix.lower() in {".mp4", ".m4v", ".mov"}]
        if not files:
            messagebox.showwarning("Belum Ada Video", "Centang minimal 1 file MP4 di daftar kiri untuk batch.")
            return

        cfg = self._build_detection_config()
        xlsx = self.workspace_root / "metadata_video.xlsx"
        self._set_running(True, f"Batch auto-scan {len(files)} video...")

        def _worker():
            ok_cnt = 0
            fail_cnt = 0
            excel_map: dict[Path, str] = {}
            total = len(files)
            try:
                for idx, vid in enumerate(files, start=1):
                    check_cancelled(self.progress_panel.cancel_event)
                    self.after(0, lambda i=idx, t=total, v=vid: self.progress_panel.append_log(f"[{i}/{t}] Scanning {v.name}..."))
                    try:
                        payload = analyze_video_blur(
                            vid,
                            cfg,
                            cancel_event=self.progress_panel.cancel_event,
                            on_progress=lambda cur, dur, i=idx, t=total, v=vid: self.after(
                                0,
                                lambda: self.progress_panel.set_progress(
                                    ((i - 1) + (cur / max(0.1, dur))) / t * 100.0,
                                    f"[{i}/{t}] {v.name} ({cur:.1f}/{dur:.1f} dtk)",
                                ),
                            ),
                        )
                        j_str = payload_to_json(payload)
                        write_mp4_metadata(vid, {"comment": j_str}, clear_existing=False)
                        excel_map[vid.resolve()] = j_str
                        ok_cnt += 1
                        self.after(
                            0,
                            lambda i=idx, t=total, v=vid, n=len(payload["regions"]): self.progress_panel.append_log(
                                f"[{i}/{t}] OK ({n} region -> MP4 comment): {v.name}"
                            ),
                        )
                    except CancelledError:
                        raise
                    except Exception as exc:
                        fail_cnt += 1
                        self.after(0, lambda i=idx, t=total, v=vid, e=exc: self.progress_panel.append_log(f"[{i}/{t}] GAGAL {v.name}: {e}"))

                if xlsx.is_file() and excel_map:
                    try:
                        synced, saved_path, used_fallback = self._write_comments_to_excel(xlsx, excel_map)
                        if used_fallback:
                            self.after(
                                0,
                                lambda s=synced, sp=saved_path.name: self.progress_panel.append_log(
                                    f"PERHATIAN: {xlsx.name} sedang dibuka di Excel. {s} baris disimpan ke {sp}."
                                ),
                            )
                        else:
                            self.after(
                                0,
                                lambda s=synced, sp=saved_path.name: self.progress_panel.append_log(
                                    f"Excel disinkronkan ({sp}): {s} baris."
                                ),
                            )
                    except Exception as exc:
                        self.after(
                            0,
                            lambda e=exc: self.progress_panel.append_log(
                                f"Gagal sinkron Excel (MP4 comment tetap tersimpan): {e}"
                            ),
                        )

                summary = f"Batch selesai — Berhasil: {ok_cnt}, Gagal: {fail_cnt}"
                self.after(0, lambda: self.progress_panel.finish(summary))
            except CancelledError as exc:
                self.after(0, lambda m=str(exc): self.progress_panel.append_log(m))
                self.after(0, lambda: self.progress_panel.finish("Batch dibatalkan."))
            finally:
                self.after(0, lambda: self._set_running(False))

        self._worker = threading.Thread(target=_worker, daemon=True)
        self._worker.start()

    def _set_running(self, running: bool, label: str = "") -> None:
        state = "disabled" if running else "normal"
        self.scan_one_btn.config(state=state)
        self.batch_btn.config(state=state)
        self.set_busy(running)
        if running:
            self.progress_panel.clear_log()
            self.progress_panel.begin(label)
