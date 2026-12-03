"""Video compression matching easy-media-compress profiles, rendered via PyAV."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from fractions import Fraction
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

# Profiles mirrored from easy-media-compress/compress_tool/constants.py & video.py
PROFILE_CRF = "crf"
PROFILE_SIZE = "size"
PROFILE_480 = "crf480"
PROFILE_720 = "crf720"
PROFILE_GIF_120 = "gif120"
PROFILE_GIF_180 = "gif180"
PROFILE_GIF_240 = "gif"
PROFILE_GIF_480 = "gif480"

PROFILE_LABELS: dict[str, str] = {
    PROFILE_CRF: "MP4 (CRF 30 Slow)",
    PROFILE_SIZE: "5 MB (Target 4.5 MB)",
    PROFILE_480: "MP4 480p",
    PROFILE_720: "MP4 720p",
    PROFILE_GIF_120: "GIF 120p",
    PROFILE_GIF_180: "GIF 180p",
    PROFILE_GIF_240: "GIF 240p",
    PROFILE_GIF_480: "GIF 480p",
}

TARGET_MB = 4.5
SIZE_AUDIO_BR = 64_000
DEFAULT_AUDIO_BR = 128_000


@dataclass
class CompressResult:
    source: Path
    output: Path
    status: str
    message: str = ""
    elapsed_sec: float = 0.0


def profile_output_path(
    src_path: Path,
    output_dir: Path | None,
    profile: str,
    *,
    source_root: Path | None = None,
    replace_original: bool = False,
) -> Path:
    """Compute output path (in-place without suffix when replace_original=True)."""
    if replace_original:
        ext = ".gif" if profile.startswith("gif") else ".mp4"
        return src_path.with_suffix(ext)

    assert output_dir is not None
    if source_root is not None:
        try:
            rel_parent = src_path.resolve().relative_to(source_root.resolve()).parent
            target_dir = output_dir / rel_parent
        except ValueError:
            target_dir = output_dir
    else:
        target_dir = output_dir

    if profile == PROFILE_SIZE:
        name = f"{src_path.stem}_smaller.mp4"
    elif profile.startswith("gif"):
        name = f"{src_path.stem}_converted.gif"
    else:
        name = f"{src_path.stem}_compressed.mp4"

    return target_dir / name


def _gif_target_height(profile: str) -> int | None:
    return {
        PROFILE_GIF_120: 120,
        PROFILE_GIF_180: 180,
        PROFILE_GIF_240: 240,
        PROFILE_GIF_480: 480,
    }.get(profile)


def _scaled_short_side(width: int, height: int, target_short: int) -> tuple[int, int]:
    short_side = min(width, height)
    if short_side <= 0 or target_short / short_side >= 1.0:
        return even_dimension(width), even_dimension(height)
    scale = target_short / short_side
    return even_dimension(width * scale), even_dimension(height * scale)


def compress_single_video(
    src_path: Path,
    dst_path: Path,
    *,
    profile: str = PROFILE_CRF,
    crf: int = 30,
    preset: str = "slow",
    cancel_event: threading.Event | None = None,
    on_progress: Callable[[float], None] | None = None,
) -> None:
    """Compress or convert a video using easy-media-compress profiles via PyAV."""
    info = probe_video(src_path)

    gif_target = _gif_target_height(profile)
    if gif_target is not None:
        if info.width <= info.height:
            gw = even_dimension(gif_target)
            gh = even_dimension(info.height * (gw / max(1, info.width)))
        else:
            gh = even_dimension(gif_target)
            gw = even_dimension(info.width * (gh / max(1, info.height)))

        def _build_gif(graph: av.filter.Graph, in_v: av.video.stream.VideoStream):
            buf = graph.add_buffer(template=in_v)
            fps_f = graph.add("fps", "15")
            scale_f = graph.add("scale", f"{gw}:{gh}:flags=lanczos")
            split_f = graph.add("split")
            pgen_f = graph.add("palettegen")
            puse_f = graph.add("paletteuse")
            sink = graph.add("buffersink")

            buf.link_to(fps_f)
            fps_f.link_to(scale_f)
            scale_f.link_to(split_f)
            split_f.link_to(pgen_f, 0, 0)
            split_f.link_to(puse_f, 1, 0)
            pgen_f.link_to(puse_f, 0, 1)
            puse_f.link_to(sink)
            return buf, sink

        transcode_video(
            src_path,
            dst_path,
            filter_builder=_build_gif,
            out_width=gw,
            out_height=gh,
            video_codec="gif",
            pix_fmt="pal8",
            fps=Fraction(15, 1),
            keep_audio=False,
            cancel_event=cancel_event,
            on_progress=on_progress,
        )
        return

    if profile == PROFILE_SIZE:
        dur = max(0.5, info.duration)
        target_bytes = int(TARGET_MB * 1024 * 1024)
        scale = 1.0
        while True:
            vbr = (target_bytes * 8 - SIZE_AUDIO_BR * dur) / dur
            if vbr < info.width * info.height * scale * scale * 0.1 and scale > 0.15:
                scale *= 0.9
            else:
                out_w = even_dimension(info.width * scale)
                out_h = even_dimension(info.height * scale)
                break
        vbr = max(80_000, int(vbr))

        def _build_size(graph: av.filter.Graph, in_v: av.video.stream.VideoStream):
            buf = graph.add_buffer(template=in_v)
            scale_f = graph.add("scale", f"{out_w}:{out_h}")
            fmt_f = graph.add("format", "yuv420p")
            sink = graph.add("buffersink")
            buf.link_to(scale_f)
            scale_f.link_to(fmt_f)
            fmt_f.link_to(sink)
            return buf, sink

        transcode_video(
            src_path,
            dst_path,
            filter_builder=_build_size,
            out_width=out_w,
            out_height=out_h,
            crf=None,
            preset=preset,
            video_bitrate=vbr,
            keep_audio=True,
            audio_bitrate=SIZE_AUDIO_BR,
            reencode_audio=True,
            cancel_event=cancel_event,
            on_progress=on_progress,
        )
        return

    if profile in {PROFILE_480, PROFILE_720}:
        target_short = 480 if profile == PROFILE_480 else 720
        out_w, out_h = _scaled_short_side(info.width, info.height, target_short)
    else:
        out_w, out_h = even_dimension(info.width), even_dimension(info.height)

    def _build_mp4(graph: av.filter.Graph, in_v: av.video.stream.VideoStream):
        buf = graph.add_buffer(template=in_v)
        if out_w != info.width or out_h != info.height:
            scale_f = graph.add("scale", f"{out_w}:{out_h}")
            fmt_f = graph.add("format", "yuv420p")
            sink = graph.add("buffersink")
            buf.link_to(scale_f)
            scale_f.link_to(fmt_f)
            fmt_f.link_to(sink)
        else:
            fmt_f = graph.add("format", "yuv420p")
            sink = graph.add("buffersink")
            buf.link_to(fmt_f)
            fmt_f.link_to(sink)
        return buf, sink

    transcode_video(
        src_path,
        dst_path,
        filter_builder=_build_mp4,
        out_width=out_w,
        out_height=out_h,
        crf=crf,
        preset=preset,
        keep_audio=True,
        audio_bitrate=DEFAULT_AUDIO_BR,
        reencode_audio=True,
        cancel_event=cancel_event,
        on_progress=on_progress,
    )


def batch_compress_videos(
    files: list[Path],
    *,
    source_root: Path | None,
    output_root: Path | None,
    profile: str = PROFILE_CRF,
    crf: int = 30,
    preset: str = "slow",
    overwrite: bool = False,
    replace_original: bool = True,
    trash_fn: Callable[[Path], None] | None = None,
    cancel_event: threading.Event | None = None,
    on_item_progress: Callable[[int, int, Path, float, float], None] | None = None,
    on_log: Callable[[str], None] | None = None,
) -> list[CompressResult]:
    """
    Sequentially compress selected videos using easy-media-compress profiles.
    When replace_original=True, writes to a staged file in the same folder,
    moves the old video to the Recycle Bin, and places the compressed file in its place.
    """
    results: list[CompressResult] = []
    total = len(files)

    for idx, src in enumerate(files, start=1):
        check_cancelled(cancel_event)
        dst = profile_output_path(
            src,
            output_root,
            profile,
            source_root=source_root,
            replace_original=replace_original,
        )

        if not replace_original and dst.exists() and dst.stat().st_size > 0 and not overwrite:
            if on_log:
                on_log(f"[{idx}/{total}] SKIP (sudah ada): {dst.name}")
            results.append(CompressResult(src, dst, "skipped", "Output sudah ada"))
            continue

        if replace_original and dst.resolve() != src.resolve() and dst.exists() and not overwrite:
            if on_log:
                on_log(f"[{idx}/{total}] SKIP (target {dst.name} sudah ada)")
            results.append(CompressResult(src, dst, "skipped", "Target sudah ada"))
            continue

        try:
            info = probe_video(src)
            src_bytes = src.stat().st_size
            if on_log:
                on_log(f"[{idx}/{total}] Kompres ({PROFILE_LABELS.get(profile, profile)}): {src.name} ...")

            t0 = time.monotonic()

            def _prog(sec: float, _idx=idx, _src=src, _dur=info.duration) -> None:
                if on_item_progress:
                    on_item_progress(_idx, total, _src, sec, _dur)

            execute_with_optional_replace(
                src,
                dst,
                lambda target: compress_single_video(
                    src,
                    target,
                    profile=profile,
                    crf=crf,
                    preset=preset,
                    cancel_event=cancel_event,
                    on_progress=_prog,
                ),
                replace_original=replace_original,
                trash_fn=trash_fn,
            )

            elapsed = time.monotonic() - t0
            src_mb = src_bytes / (1024 * 1024)
            dst_mb = dst.stat().st_size / (1024 * 1024)
            action_note = " (lama -> Recycle Bin)" if replace_original else ""
            if on_log:
                on_log(
                    f"[{idx}/{total}] OK{action_note} ({elapsed:.1f}d | {src_mb:.2f} MB -> {dst_mb:.2f} MB): {dst.name}"
                )
            results.append(CompressResult(src, dst, "done", f"{dst_mb:.2f} MB", elapsed))

        except CancelledError:
            raise
        except Exception as exc:
            if on_log:
                on_log(f"[{idx}/{total}] GAGAL {src.name}: {exc}")
            results.append(CompressResult(src, dst, "failed", str(exc)))

    return results
