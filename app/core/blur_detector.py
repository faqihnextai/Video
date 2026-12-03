"""Automated time-ranged blur region detection (OCR + SIMRS UI Panels + Template Matching)."""

from __future__ import annotations

import asyncio
import json
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import av
import cv2
import numpy as np

from .video_io import check_cancelled, probe_video

DEFAULT_SENSITIVE_KEYWORDS = [
    "baidowi",
    "magang",
    "superadmin",
    "malik_magang",
    "iqbaal",
    "azriel",
    "keanu",
    "dpjp",
    "nama pasien",
    "tanggal lahir",
    "tgl lahir",
    "nik",
    "billing pasien",
    "pembayaran pasien",
    "alamat",
]

# Field labels where sensitive user/patient values sit immediately to the right of the label
RIGHT_EXPAND_LABELS = (
    "nama pasien",
    "dpjp",
    "tanggal lahir",
    "tgl lahir",
    "tanggal masuk",
    "tgl masuk",
    "billing pasien",
    "pembayaran pasien",
    "nik",
    "alamat",
    "dokter",
)

REGEX_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("pola_dokter", re.compile(r"\b(?:dr|drg)\.\s*[A-Za-z]{2,}", re.IGNORECASE)),
    ("pola_rm_nik", re.compile(r"\b0\d{7,15}\b|\b\d{12,16}\b")),
    ("pola_tanggal", re.compile(r"\b\d{2}/\d{2}/\d{4}\b")),
]


@dataclass
class OcrBox:
    text: str
    x: int
    y: int
    w: int
    h: int
    score: float = 1.0


@dataclass
class BlurRegion:
    label: str
    x: int
    y: int
    w: int
    h: int
    start: float
    end: float
    source: str = "auto"

    def to_dict(self) -> dict:
        return {
            "label": self.label,
            "x": int(self.x),
            "y": int(self.y),
            "w": int(self.w),
            "h": int(self.h),
            "start": round(float(self.start), 2),
            "end": round(float(self.end), 2),
            "source": self.source,
        }


@dataclass
class DetectionConfig:
    ocr_engine: str = "winrt"  # "winrt", "rapidocr", "none"
    sample_interval: float = 1.0
    frame_diff_threshold: float = 1.5
    detect_simrs_panels: bool = True
    include_header_user: bool = True
    include_left_panel: bool = True
    include_center_profile: bool = True
    include_right_panel: bool = True
    include_table_cols: bool = True
    detect_keywords: bool = True
    detect_regex: bool = True
    keywords: list[str] = field(default_factory=lambda: list(DEFAULT_SENSITIVE_KEYWORDS))
    expand_right_px: int = 210
    template_paths: list[Path] = field(default_factory=list)
    template_threshold: float = 0.82
    padding_px: int = 4
    merge_gap_sec: float = 1.25


class _OcrRunner:
    """Lazy-initialized OCR backend supporting fast Windows WinRT OCR and RapidOCR ML."""

    def __init__(self, engine_name: str) -> None:
        self.engine_name = engine_name
        self._rapid = None
        self._winrt_engine = None
        self._loop: asyncio.AbstractEventLoop | None = None

    def run(self, bgr: np.ndarray) -> list[OcrBox]:
        if self.engine_name == "none":
            return []
        if self.engine_name == "rapidocr":
            return self._run_rapidocr(bgr)
        return self._run_winrt(bgr)

    def _run_rapidocr(self, bgr: np.ndarray) -> list[OcrBox]:
        if self._rapid is None:
            from rapidocr_onnxruntime import RapidOCR

            self._rapid = RapidOCR(use_cls=False)
        res, _ = self._rapid(bgr, use_cls=False)
        boxes: list[OcrBox] = []
        for poly, text, score in res or []:
            xs = [p[0] for p in poly]
            ys = [p[1] for p in poly]
            x1, y1 = int(min(xs)), int(min(ys))
            x2, y2 = int(max(xs)), int(max(ys))
            boxes.append(OcrBox(str(text), x1, y1, max(1, x2 - x1), max(1, y2 - y1), float(score)))
        return boxes

    def _run_winrt(self, bgr: np.ndarray) -> list[OcrBox]:
        from winrt.windows.globalization import Language
        from winrt.windows.graphics.imaging import BitmapAlphaMode, BitmapPixelFormat, SoftwareBitmap
        from winrt.windows.media.ocr import OcrEngine
        from winrt.windows.storage.streams import DataWriter

        if self._winrt_engine is None:
            self._winrt_engine = OcrEngine.try_create_from_user_profile_languages() or OcrEngine.try_create_from_language(
                Language("en-US")
            )
        if self._winrt_engine is None:
            return self._run_rapidocr(bgr)

        # Upscale 2x so small UI fonts (e.g. username, DPJP) are recognized accurately (~0.4s)
        scale = 2.0
        scaled = cv2.resize(bgr, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
        bgra = cv2.cvtColor(scaled, cv2.COLOR_BGR2BGRA).tobytes()
        sh, sw = scaled.shape[:2]

        async def _recognize():
            dw = DataWriter()
            dw.write_bytes(bgra)
            ibuf = dw.detach_buffer()
            sbmp = SoftwareBitmap.create_copy_from_buffer(
                ibuf, BitmapPixelFormat.BGRA8, sw, sh, BitmapAlphaMode.PREMULTIPLIED
            )
            return await self._winrt_engine.recognize_async(sbmp)

        if self._loop is None or self._loop.is_closed():
            self._loop = asyncio.new_event_loop()
        res = self._loop.run_until_complete(_recognize())

        boxes: list[OcrBox] = []
        for line in res.lines:
            if not line.words:
                continue
            xs = [w.bounding_rect.x for w in line.words]
            ys = [w.bounding_rect.y for w in line.words]
            x2 = [w.bounding_rect.x + w.bounding_rect.width for w in line.words]
            y2 = [w.bounding_rect.y + w.bounding_rect.height for w in line.words]
            bx = int(min(xs) / scale)
            by = int(min(ys) / scale)
            bw = max(1, int((max(x2) - min(xs)) / scale))
            bh = max(1, int((max(y2) - min(ys)) / scale))
            boxes.append(OcrBox(str(line.text), bx, by, bw, bh, 0.95))
        return boxes

    def close(self) -> None:
        if self._loop is not None and not self._loop.is_closed():
            self._loop.close()
            self._loop = None


def _detect_simrs_blue_headers(bgr: np.ndarray) -> list[tuple[int, int, int, int]]:
    """Detect cyan/blue SIMRS panel title bars around y=80..120."""
    h, w = bgr.shape[:2]
    hsv = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV)
    # SIMRS cyan/blue title bar hue (~88..112), tolerant of modal dimming backdrop (V>=65)
    mask = cv2.inRange(hsv, np.array([88, 100, 65]), np.array([112, 255, 255]))
    # Restrict search band to panel header band (between tab bar and content)
    band_top = int(h * 0.11)
    band_bot = int(h * 0.22)
    roi = mask[band_top:band_bot, :]

    contours, _ = cv2.findContours(roi, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    headers: list[tuple[int, int, int, int]] = []
    for cnt in contours:
        x, y, cw, ch = cv2.boundingRect(cnt)
        if cw >= 120 and 16 <= ch <= 42:
            headers.append((x, y + band_top, cw, ch))
    headers.sort(key=lambda b: b[0])
    return headers


def _text_in_rect(ocr_boxes: list[OcrBox], rx: int, ry: int, rw: int, rh: int) -> str:
    parts = []
    for b in ocr_boxes:
        cx = b.x + b.w / 2
        cy = b.y + b.h / 2
        if rx <= cx <= rx + rw and ry <= cy <= ry + rh:
            parts.append(b.text)
    return " ".join(parts).lower()


def _is_covered_by_panel(
    bx: int,
    by: int,
    bw: int,
    bh: int,
    panel_hits: list[tuple[str, int, int, int, int, str]],
) -> bool:
    """Return True if at least 80% of box area already sits inside a detected panel/table blur."""
    area = max(1, bw * bh)
    bx2, by2 = bx + bw, by + bh
    for _lbl, px, py, pw, ph, _src in panel_hits:
        ix1, iy1 = max(bx, px), max(by, py)
        ix2, iy2 = min(bx2, px + pw), min(by2, py + ph)
        if ix2 > ix1 and iy2 > iy1:
            if ((ix2 - ix1) * (iy2 - iy1)) / area >= 0.80:
                return True
    return False


def _detect_frame_regions(
    bgr: np.ndarray,
    ocr_boxes: list[OcrBox],
    cfg: DetectionConfig,
    templates: list[tuple[str, np.ndarray]],
) -> list[tuple[str, int, int, int, int, str]]:
    """Return list of (label, x, y, w, h, source) detected on a single frame."""
    fh, fw = bgr.shape[:2]
    panel_hits: list[tuple[str, int, int, int, int, str]] = []
    hits: list[tuple[str, int, int, int, int, str]] = []

    if cfg.detect_simrs_panels:
        if cfg.include_header_user and fw >= 1000:
            hx = max(0, fw - 225)
            panel_hits.append(("header_user", hx, 2, min(220, fw - hx), 48, "simrs_panel"))

        headers = _detect_simrs_blue_headers(bgr)
        for px, py, pw, ph in headers:
            if cfg.include_left_panel and px < fw * 0.08 and 150 <= pw <= fw * 0.30:
                ly = py + ph + 36
                lh = max(40, fh - ly - 38)
                panel_hits.append(("panel_kiri", px + 4, ly, max(40, pw - 8), lh, "simrs_panel"))

            elif cfg.include_center_profile and fw * 0.14 <= px <= fw * 0.32 and pw >= fw * 0.35:
                body_txt = _text_in_rect(ocr_boxes, px, py + ph, pw, 120)
                if "pilih pasien terlebih dahulu" not in body_txt and (
                    any(k in body_txt for k in ("dpjp", "opjp", "lahir", "masuk", "billing", "pasien", "ubah profile", "alergi", "/"))
                    or not ocr_boxes
                ):
                    prof_x = px + 88
                    prof_w = max(120, min(pw - 180, int(fw * 0.50)))
                    panel_hits.append(("profil_tengah", prof_x, py + ph + 4, prof_w, 92, "simrs_panel"))

            elif cfg.include_right_panel and px >= fw * 0.68 and pw <= fw * 0.35:
                right_txt = _text_in_rect(ocr_boxes, px, py + ph, pw, fh - (py + ph))
                if "tidak ada histori" not in right_txt:
                    ry = py + ph + 4
                    rh = max(40, fh - ry - 36)
                    panel_hits.append(("panel_kanan", px + 4, ry, max(40, pw - 8), rh, "simrs_panel"))

        if cfg.include_table_cols and ocr_boxes:
            for b in ocr_boxes:
                tl = b.text.strip().lower()
                if any(col in tl for col in ("nama pasien", "no rm", "no. rm", "dokter")) and 160 <= b.y <= 300:
                    col_w = max(b.w + 70, 150)
                    col_h = max(60, fh - (b.y + b.h) - 52)
                    label = "tabel_kolom_" + re.sub(r"[^a-z0-9]+", "_", tl).strip("_")
                    panel_hits.append((label, max(0, b.x - 6), b.y + b.h + 4, min(col_w, fw - b.x), col_h, "simrs_table"))

    hits.extend(panel_hits)

    # Keyword & Regex OCR Matching (skip boxes already enclosed in panel/table regions)
    if ocr_boxes and (cfg.detect_keywords or cfg.detect_regex):
        kw_list = [k.strip().lower() for k in cfg.keywords if k.strip()]
        for b in ocr_boxes:
            if _is_covered_by_panel(b.x, b.y, b.w, b.h, panel_hits):
                continue

            tl = b.text.strip().lower()
            matched_label = None

            if cfg.detect_keywords:
                for kw in kw_list:
                    if kw in tl:
                        matched_label = f"teks_{kw.replace(' ', '_')[:20]}"
                        break

            if matched_label is None and cfg.detect_regex:
                for pat_name, pat in REGEX_PATTERNS:
                    if pat.search(b.text):
                        matched_label = pat_name
                        break

            if matched_label is not None:
                rx, ry, rw, rh = b.x, b.y, b.w, b.h
                is_table_header = any(
                    src == "simrs_table" and abs(ry - py) <= 28 for _l, _px, py, _pw, _ph, src in panel_hits
                )
                if is_table_header:
                    continue
                if any(lbl in tl for lbl in RIGHT_EXPAND_LABELS):
                    rw = min(fw - rx, rw + cfg.expand_right_px)
                hits.append((matched_label, rx, ry, rw, rh, "ocr"))

    # Image Template Matching
    if templates:
        gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
        for tmpl_name, tmpl_gray in templates:
            th, tw = tmpl_gray.shape[:2]
            if th > fh or tw > fw:
                continue
            res = cv2.matchTemplate(gray, tmpl_gray, cv2.TM_CCOEFF_NORMED)
            _, max_val, _, max_loc = cv2.minMaxLoc(res)
            if max_val >= cfg.template_threshold:
                hits.append((f"gambar_{tmpl_name}", int(max_loc[0]), int(max_loc[1]), tw, th, "template"))

    # Apply padding and clamp to frame bounds
    padded: list[tuple[str, int, int, int, int, str]] = []
    pad = max(0, int(cfg.padding_px))
    for label, x, y, w, h, src in hits:
        nx = max(0, x - pad)
        ny = max(0, y - pad)
        nw = min(fw - nx, w + 2 * pad)
        nh = min(fh - ny, h + 2 * pad)
        if nw >= 4 and nh >= 4:
            padded.append((label, nx, ny, nw, nh, src))
    return padded


def _boxes_compatible(a: BlurRegion, b_coords: tuple[int, int, int, int]) -> bool:
    bx, by, bw, bh = b_coords
    ax2, ay2 = a.x + a.w, a.y + a.h
    bx2, by2 = bx + bw, by + bh

    ix1, iy1 = max(a.x, bx), max(a.y, by)
    ix2, iy2 = min(ax2, bx2), min(ay2, by2)
    if ix2 > ix1 and iy2 > iy1:
        inter = (ix2 - ix1) * (iy2 - iy1)
        union = a.w * a.h + bw * bh - inter
        if union > 0 and (inter / union) >= 0.45:
            return True

    acx, acy = a.x + a.w / 2, a.y + a.h / 2
    bcx, bcy = bx + bw / 2, by + bh / 2
    return abs(acx - bcx) <= 25 and abs(acy - bcy) <= 25 and abs(a.w - bw) <= 40 and abs(a.h - bh) <= 30


def _merge_timeline(
    timeline_hits: list[tuple[float, float, list[tuple[str, int, int, int, int, str]]]],
    merge_gap_sec: float,
) -> list[BlurRegion]:
    """Merge consecutive frame hits with matching labels & overlapping coordinates into time ranges."""
    active: list[BlurRegion] = []
    finished: list[BlurRegion] = []

    for t_start, t_end, hits in timeline_hits:
        matched_active: set[int] = set()
        new_regions: list[BlurRegion] = []

        for label, x, y, w, h, src in hits:
            best_idx = None
            for idx, reg in enumerate(active):
                if idx in matched_active:
                    continue
                if reg.label == label and (t_start - reg.end) <= merge_gap_sec and _boxes_compatible(reg, (x, y, w, h)):
                    best_idx = idx
                    break

            if best_idx is not None:
                reg = active[best_idx]
                nx = min(reg.x, x)
                ny = min(reg.y, y)
                nx2 = max(reg.x + reg.w, x + w)
                ny2 = max(reg.y + reg.h, y + h)
                reg.x, reg.y, reg.w, reg.h = nx, ny, nx2 - nx, ny2 - ny
                reg.end = max(reg.end, t_end)
                matched_active.add(best_idx)
            else:
                new_regions.append(BlurRegion(label=label, x=x, y=y, w=w, h=h, start=t_start, end=t_end, source=src))

        still_active: list[BlurRegion] = []
        for idx, reg in enumerate(active):
            if idx in matched_active or (t_start - reg.end) <= merge_gap_sec:
                still_active.append(reg)
            else:
                finished.append(reg)

        active = still_active + new_regions

    finished.extend(active)
    finished.sort(key=lambda r: (r.start, r.y, r.x))
    return finished


def analyze_video_blur(
    video_path: Path,
    cfg: DetectionConfig | None = None,
    *,
    cancel_event: threading.Event | None = None,
    on_progress: Callable[[float, float], None] | None = None,
    on_log: Callable[[str], None] | None = None,
) -> dict:
    """
    Scan a video across time, detect text/SIMRS panels/templates, and return
    time-ranged blur JSON payload ready for MP4 comment metadata.
    """
    cfg = cfg or DetectionConfig()
    info = probe_video(video_path)
    duration = max(0.1, info.duration)
    interval = max(0.25, float(cfg.sample_interval))

    templates: list[tuple[str, np.ndarray]] = []
    for tp in cfg.template_paths:
        if tp.is_file():
            img = cv2.imread(str(tp), cv2.IMREAD_GRAYSCALE)
            if img is not None:
                templates.append((tp.stem, img))

    runner = _OcrRunner(cfg.ocr_engine)
    timeline_hits: list[tuple[float, float, list[tuple[str, int, int, int, int, str]]]] = []

    prev_small: np.ndarray | None = None
    prev_hits: list[tuple[str, int, int, int, int, str]] = []
    ocr_runs = 0
    sampled_count = 0

    try:
        with av.open(str(video_path), mode="r") as inp:
            v_stream = inp.streams.video[0]
            tb = float(v_stream.time_base) if v_stream.time_base else (1.0 / 30.0)
            next_sample_t = 0.0

            for frame in inp.decode(v_stream):
                check_cancelled(cancel_event)
                t = float(frame.pts * tb) if frame.pts is not None else next_sample_t
                if t + 1e-4 < next_sample_t:
                    continue

                bgr = frame.to_ndarray(format="bgr24")
                small = cv2.cvtColor(cv2.resize(bgr, (344, 156)), cv2.COLOR_BGR2GRAY)

                changed = True
                if prev_small is not None:
                    diff = float(np.mean(cv2.absdiff(small, prev_small)))
                    if diff < cfg.frame_diff_threshold:
                        changed = False

                if changed:
                    ocr_boxes = runner.run(bgr)
                    hits = _detect_frame_regions(bgr, ocr_boxes, cfg, templates)
                    prev_small = small
                    prev_hits = hits
                    ocr_runs += 1
                else:
                    hits = prev_hits

                t_end = min(duration, t + interval)
                timeline_hits.append((t, t_end, hits))
                sampled_count += 1
                next_sample_t = t + interval

                if on_progress:
                    on_progress(min(duration, t_end), duration)
    finally:
        runner.close()

    regions = _merge_timeline(timeline_hits, cfg.merge_gap_sec)
    if on_log:
        on_log(
            f"{video_path.name}: {sampled_count} sample frame ({ocr_runs}x scan detail) -> {len(regions)} region blur"
        )

    return {
        "baseWidth": info.width,
        "baseHeight": info.height,
        "duration": round(duration, 2),
        "regions": [r.to_dict() for r in regions],
    }


def payload_to_json(payload: dict) -> str:
    """Serialize blur regions payload to compact single-line JSON for MP4 comment tag."""
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
