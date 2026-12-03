"""Shared PyAV video inspection, frame grabbing, and transcoding utilities."""

from __future__ import annotations

import os
import threading
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any, Callable

import av
import numpy as np
from PIL import Image
from send2trash import send2trash

VIDEO_EXTENSIONS = {".mp4", ".mkv", ".mov", ".webm", ".avi", ".m4v"}
SKIP_DIRS = {"Server", "app", ".git", "__pycache__", "Video_Cropped", "Video_Compressed"}


class CancelledError(Exception):
    """Raised when the user cancels an active batch operation."""


@dataclass(frozen=True)
class VideoInfo:
    path: Path
    width: int
    height: int
    duration: float
    fps: float
    video_codec: str
    pix_fmt: str
    has_audio: bool
    audio_codec: str
    sample_rate: int
    channels: int
    size_bytes: int


def even_dimension(value: float) -> int:
    """Clamp dimension to an even integer >= 2 for yuv420p/libx264."""
    return max(2, int(value) // 2 * 2)


def check_cancelled(cancel_event: threading.Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise CancelledError("Proses dibatalkan oleh pengguna.")


def scan_videos(paths: list[Path], skip_dirs: set[str] | None = None) -> list[Path]:
    """Expand files/directories into a sorted, deduplicated list of video paths."""
    excluded = SKIP_DIRS if skip_dirs is None else skip_dirs
    seen: set[Path] = set()
    results: list[Path] = []

    for item in paths:
        if item.is_file():
            if item.suffix.lower() in VIDEO_EXTENSIONS:
                resolved = item.resolve()
                if resolved not in seen:
                    seen.add(resolved)
                    results.append(resolved)
        elif item.is_dir():
            root = item.resolve()
            for f in sorted(root.rglob("*")):
                if not f.is_file() or f.suffix.lower() not in VIDEO_EXTENSIONS:
                    continue
                rel_parts = f.relative_to(root).parts
                if any(part in excluded or part.startswith(".") for part in rel_parts):
                    continue
                resolved = f.resolve()
                if resolved not in seen:
                    seen.add(resolved)
                    results.append(resolved)

    return results


def probe_video(path: Path) -> VideoInfo:
    """Read stream dimensions, duration, codecs, and audio info via PyAV."""
    with av.open(str(path), mode="r") as container:
        v_stream = container.streams.video[0] if container.streams.video else None
        if v_stream is None:
            raise ValueError(f"Tidak ditemukan stream video pada {path.name}")

        a_stream = container.streams.audio[0] if container.streams.audio else None

        duration = 0.0
        if container.duration is not None and container.duration > 0:
            duration = float(container.duration / av.time_base)
        elif v_stream.duration is not None and v_stream.time_base is not None:
            duration = float(v_stream.duration * v_stream.time_base)

        rate = v_stream.average_rate or v_stream.guessed_rate or Fraction(30, 1)
        fps = float(rate) if rate else 30.0

        return VideoInfo(
            path=path,
            width=int(v_stream.width),
            height=int(v_stream.height),
            duration=round(max(0.0, duration), 3),
            fps=round(fps, 3),
            video_codec=str(v_stream.codec_context.name or ""),
            pix_fmt=str(v_stream.codec_context.pix_fmt or ""),
            has_audio=a_stream is not None,
            audio_codec=str(a_stream.codec_context.name or "") if a_stream else "",
            sample_rate=int(a_stream.sample_rate or 0) if a_stream else 0,
            channels=int(a_stream.channels or 0) if a_stream else 0,
            size_bytes=int(path.stat().st_size),
        )


def grab_preview_frame(path: Path, timestamp_sec: float = 0.5) -> Image.Image:
    """Decode one representative frame from the video as a PIL Image."""
    with av.open(str(path), mode="r") as container:
        v_stream = container.streams.video[0]
        if timestamp_sec > 0 and container.duration:
            target_ts = int(min(timestamp_sec, float(container.duration / av.time_base) * 0.8) * av.time_base)
            if target_ts > 0:
                try:
                    container.seek(target_ts, any_frame=False, backward=True)
                except av.error.FFmpegError:
                    pass

        for frame in container.decode(v_stream):
            return frame.to_image()

    raise ValueError(f"Gagal membaca frame preview dari {path.name}")


def make_temp_path(dst_path: Path) -> Path:
    """Return a sibling temporary path for atomic output writes."""
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dst_path.with_name(f".tmp_{dst_path.stem}{dst_path.suffix}")
    if tmp_path.exists():
        tmp_path.unlink()
    return tmp_path


def default_move_to_trash(path: Path) -> None:
    """Send a file to the OS Recycle Bin / Trash."""
    send2trash(str(path))


def execute_with_optional_replace(
    src_path: Path,
    dst_path: Path,
    work_fn: Callable[[Path], Any],
    *,
    replace_original: bool,
    trash_fn: Callable[[Path], None] | None = None,
) -> Any:
    """
    Run work_fn writing to dst_path directly, or (when replace_original=True)
    to a staged sibling file first, moving src_path to the Recycle Bin only after success.
    """
    if not replace_original:
        return work_fn(dst_path)

    move_to_trash = trash_fn or default_move_to_trash
    staged_dst = dst_path.with_name(f".staged_{dst_path.stem}_{os.getpid()}{dst_path.suffix}")
    if staged_dst.exists():
        staged_dst.unlink()

    try:
        result = work_fn(staged_dst)
        if not staged_dst.is_file() or staged_dst.stat().st_size == 0:
            raise RuntimeError("File hasil proses tidak valid.")

        move_to_trash(src_path)
        if dst_path.resolve() != src_path.resolve() and dst_path.exists():
            move_to_trash(dst_path)
        staged_dst.replace(dst_path)
        return result
    except BaseException:
        if staged_dst.exists():
            try:
                staged_dst.unlink()
            except OSError:
                pass
        raise


def transcode_video(
    src_path: Path,
    dst_path: Path,
    *,
    filter_builder: Callable[
        [av.filter.Graph, av.video.stream.VideoStream],
        tuple[av.filter.context.FilterContext, av.filter.context.FilterContext],
    ],
    out_width: int,
    out_height: int,
    video_codec: str = "libx264",
    pix_fmt: str = "yuv420p",
    fps: Fraction | int | None = None,
    crf: int | None = 20,
    preset: str = "veryfast",
    video_bitrate: int | None = None,
    keep_audio: bool = True,
    audio_bitrate: int = 128_000,
    reencode_audio: bool = False,
    cancel_event: threading.Event | None = None,
    on_progress: Callable[[float], None] | None = None,
) -> None:
    """
    Transcode a single video through a PyAV filter graph with atomic output,
    VFR-safe monotonic timestamps, progress reporting, and cancellation.
    """
    info = probe_video(src_path)
    tmp_path = make_temp_path(dst_path)

    container_opts = {"movflags": "faststart"} if dst_path.suffix.lower() in {".mp4", ".m4v", ".mov"} else {}

    try:
        with av.open(str(src_path), mode="r") as inp, av.open(str(tmp_path), mode="w", options=container_opts) as out:
            in_v = inp.streams.video[0]
            in_a = inp.streams.audio[0] if (keep_audio and inp.streams.audio) else None

            target_rate = fps if fps is not None else (in_v.average_rate or Fraction(30, 1))
            out_v = out.add_stream(video_codec, rate=target_rate)
            out_v.width = out_width
            out_v.height = out_height
            out_v.pix_fmt = pix_fmt

            if video_codec == "libx264":
                opts: dict[str, str] = {"preset": preset}
                if video_bitrate is not None and video_bitrate > 0:
                    out_v.bit_rate = int(video_bitrate)
                elif crf is not None:
                    opts["crf"] = str(crf)
                out_v.options = opts

            # Preserve input time_base for VFR recordings unless GIF
            if video_codec != "gif" and in_v.time_base is not None:
                out_v.time_base = in_v.time_base

            out_a = None
            resampler = None
            copy_audio = False
            if in_a is not None:
                if not reencode_audio and in_a.codec_context.name == "aac" and dst_path.suffix.lower() in {".mp4", ".m4v", ".mov"}:
                    out_a = out.add_stream_from_template(in_a)
                    copy_audio = True
                elif dst_path.suffix.lower() != ".gif":
                    out_a = out.add_stream("aac", rate=in_a.sample_rate or 48000)
                    out_a.layout = "stereo" if (in_a.channels or 2) >= 2 else "mono"
                    out_a.bit_rate = audio_bitrate
                    resampler = av.AudioResampler(
                        format="fltp",
                        layout=out_a.layout.name,
                        rate=out_a.sample_rate,
                    )

            out.start_encoding()

            graph = av.filter.Graph()
            buf_ctx, sink_ctx = filter_builder(graph, in_v)
            graph.configure()

            demux_streams = [in_v] + ([in_a] if in_a is not None else [])
            last_v_pts: int | None = None
            last_a_dts: int | None = None
            v_frame_idx = 0

            def _drain_filter() -> None:
                nonlocal last_v_pts, v_frame_idx
                while True:
                    try:
                        filt = sink_ctx.pull()
                    except (av.BlockingIOError, av.EOFError):
                        break
                    filt.pict_type = 0
                    if video_codec == "gif":
                        filt.pts = v_frame_idx
                        v_frame_idx += 1
                    else:
                        if filt.pts is not None and in_v.time_base is not None and out_v.time_base is not None:
                            pts = int(Fraction(filt.pts) * in_v.time_base / out_v.time_base)
                        else:
                            pts = v_frame_idx
                        v_frame_idx += 1
                        if last_v_pts is not None and pts <= last_v_pts:
                            pts = last_v_pts + 1
                        filt.pts = pts
                        last_v_pts = pts

                    for epkt in out_v.encode(filt):
                        out.mux(epkt)

                    if on_progress and info.duration > 0 and filt.pts is not None and out_v.time_base is not None:
                        sec = float(filt.pts * out_v.time_base)
                        on_progress(min(info.duration, max(0.0, sec)))

            for pkt in inp.demux(demux_streams):
                check_cancelled(cancel_event)
                if pkt.dts is None:
                    continue

                if pkt.stream.type == "video":
                    for frame in pkt.decode():
                        buf_ctx.push(frame)
                        _drain_filter()
                elif pkt.stream.type == "audio" and out_a is not None:
                    if copy_audio:
                        pkt.rescale_ts(out_a.time_base)
                        if last_a_dts is not None and pkt.dts <= last_a_dts:
                            shift = last_a_dts + 1 - pkt.dts
                            pkt.dts += shift
                            if pkt.pts is not None:
                                pkt.pts += shift
                        last_a_dts = pkt.dts
                        pkt.stream = out_a
                        out.mux(pkt)
                    else:
                        for aframe in pkt.decode():
                            for rframe in resampler.resample(aframe):
                                for epkt in out_a.encode(rframe):
                                    out.mux(epkt)

            # Flush video decoder -> filter graph -> encoder
            check_cancelled(cancel_event)
            for frame in in_v.decode(None):
                buf_ctx.push(frame)
                _drain_filter()
            buf_ctx.push(None)
            _drain_filter()

            for epkt in out_v.encode(None):
                out.mux(epkt)

            if out_a is not None and not copy_audio and resampler is not None:
                for rframe in resampler.resample(None):
                    for epkt in out_a.encode(rframe):
                        out.mux(epkt)
                for epkt in out_a.encode(None):
                    out.mux(epkt)

        if on_progress and info.duration > 0:
            on_progress(info.duration)

        tmp_path.replace(dst_path)
    except BaseException:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise
