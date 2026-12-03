"""Batch pixel-range video cropping powered by PyAV."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import av

from .video_io import (
    CancelledError,
    check_cancelled,
    even_dimension,
    execute_with_optional_replace,
    probe_video,
    transcode_video,
)


@dataclass
class CropResult:
    source: Path
    output: Path
    status: str  # "done", "skipped", "failed"
    message: str = ""
    elapsed_sec: float = 0.0


def crop_single_video(
    src_path: Path,
    dst_path: Path,
    *,
    x: int,
    y: int,
    width: int,
    height: int,
    crf: int = 20,
    preset: str = "veryfast",
    keep_audio: bool = True,
    cancel_event: threading.Event | None = None,
    on_progress: Callable[[float], None] | None = None,
) -> tuple[int, int]:
    """Crop a single video to (x, y, width, height) using PyAV filter graph."""
    info = probe_video(src_path)

    cx = max(0, min(info.width - 2, int(x)))
    cy = max(0, min(info.height - 2, int(y)))
    cw = even_dimension(min(info.width - cx, max(2, int(width))))
    ch = even_dimension(min(info.height - cy, max(2, int(height))))

    def _build_graph(graph: av.filter.Graph, in_v: av.video.stream.VideoStream):
        buf = graph.add_buffer(template=in_v)
        crop_f = graph.add("crop", f"{cw}:{ch}:{cx}:{cy}")
        fmt_f = graph.add("format", "yuv420p")
        sink = graph.add("buffersink")
        buf.link_to(crop_f)
        crop_f.link_to(fmt_f)
        fmt_f.link_to(sink)
        return buf, sink

    transcode_video(
        src_path,
        dst_path,
        filter_builder=_build_graph,
        out_width=cw,
        out_height=ch,
        crf=crf,
        preset=preset,
        keep_audio=keep_audio,
        cancel_event=cancel_event,
        on_progress=on_progress,
    )
    return cw, ch


def batch_crop_videos(
    files: list[Path],
    *,
    source_root: Path | None,
    output_root: Path | None,
    x: int,
    y: int,
    width: int,
    height: int,
    crf: int = 20,
    preset: str = "veryfast",
    keep_audio: bool = True,
    overwrite: bool = False,
    replace_original: bool = True,
    trash_fn: Callable[[Path], None] | None = None,
    cancel_event: threading.Event | None = None,
    on_item_progress: Callable[[int, int, Path, float, float], None] | None = None,
    on_log: Callable[[str], None] | None = None,
) -> list[CropResult]:
    """
    Sequentially crop selected videos one-by-one with resume & bounds checks.
    When replace_original=True, writes to a staged sibling file, sends old video to
    Recycle Bin, and places the cropped video at the exact same path and name.
    """
    results: list[CropResult] = []
    total = len(files)

    for idx, src in enumerate(files, start=1):
        check_cancelled(cancel_event)

        if replace_original:
            dst = src.with_suffix(".mp4")
        else:
            assert output_root is not None
            if source_root is not None:
                try:
                    rel = src.resolve().relative_to(source_root.resolve())
                    dst = (output_root / rel).with_suffix(".mp4")
                except ValueError:
                    dst = output_root / f"{src.stem}.mp4"
            else:
                dst = output_root / f"{src.stem}.mp4"

        if not replace_original and dst.exists() and dst.stat().st_size > 0 and not overwrite:
            if on_log:
                on_log(f"[{idx}/{total}] SKIP (sudah ada): {src.name}")
            results.append(CropResult(src, dst, "skipped", "Output sudah ada"))
            continue

        if replace_original and dst.resolve() != src.resolve() and dst.exists() and not overwrite:
            if on_log:
                on_log(f"[{idx}/{total}] SKIP (target {dst.name} sudah ada)")
            results.append(CropResult(src, dst, "skipped", "Target sudah ada"))
            continue

        try:
            info = probe_video(src)
            if info.width < x + width or info.height < y + height:
                msg = (
                    f"[{idx}/{total}] SKIP (resolusi {info.width}x{info.height} "
                    f"terlalu kecil untuk crop {width}x{height} @ ({x},{y})): {src.name}"
                )
                if on_log:
                    on_log(msg)
                results.append(CropResult(src, dst, "skipped", "Resolusi di bawah target crop"))
                continue

            if replace_original and x == 0 and y == 0 and info.width == width and info.height == height and not overwrite:
                if on_log:
                    on_log(f"[{idx}/{total}] SKIP (sudah berukuran {width}x{height}): {src.name}")
                results.append(CropResult(src, dst, "skipped", "Sudah sesuai ukuran target"))
                continue

            src_bytes = src.stat().st_size
            if on_log:
                on_log(f"[{idx}/{total}] Memproses crop: {src.name} ...")

            t0 = time.monotonic()

            def _prog(sec: float, _idx=idx, _src=src, _dur=info.duration) -> None:
                if on_item_progress:
                    on_item_progress(_idx, total, _src, sec, _dur)

            cw, ch = execute_with_optional_replace(
                src,
                dst,
                lambda target: crop_single_video(
                    src,
                    target,
                    x=x,
                    y=y,
                    width=width,
                    height=height,
                    crf=crf,
                    preset=preset,
                    keep_audio=keep_audio,
                    cancel_event=cancel_event,
                    on_progress=_prog,
                ),
                replace_original=replace_original,
                trash_fn=trash_fn,
            )

            elapsed = time.monotonic() - t0
            src_mb = src_bytes / (1024 * 1024)
            dst_mb = dst.stat().st_size / (1024 * 1024)
            note = " (lama -> Recycle Bin)" if replace_original else ""
            if on_log:
                on_log(
                    f"[{idx}/{total}] OK{note} ({cw}x{ch} | {elapsed:.1f}d | {src_mb:.2f} MB -> {dst_mb:.2f} MB): {dst.name}"
                )
            results.append(CropResult(src, dst, "done", f"{cw}x{ch}", elapsed))

        except CancelledError:
            raise
        except Exception as exc:
            if on_log:
                on_log(f"[{idx}/{total}] GAGAL {src.name}: {exc}")
            results.append(CropResult(src, dst, "failed", str(exc)))

    return results
