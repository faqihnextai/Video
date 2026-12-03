"""MP4 video merger powered by PyAV (packet remux or universal re-encode, no FFmpeg CLI)."""

from __future__ import annotations

import threading
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Callable

import av
import numpy as np

from .video_io import VideoInfo, check_cancelled, even_dimension, make_temp_path, probe_video


@dataclass
class MergeAnalysis:
    can_remux: bool
    reasons: list[str]
    infos: list[VideoInfo]
    any_audio: bool
    total_duration: float
    rec_width: int
    rec_height: int
    rec_fps: float


def analyze_merge(paths: list[Path]) -> MergeAnalysis:
    """Inspect clips to decide if lossless packet remuxing is possible or re-encode is needed."""
    if len(paths) < 2:
        raise ValueError("Minimal pilih 2 video untuk digabungkan.")

    infos = [probe_video(p) for p in paths]
    first = infos[0]
    can_remux = True
    reasons: list[str] = []
    any_audio = any(i.has_audio for i in infos)

    for info in infos[1:]:
        if info.width != first.width or info.height != first.height:
            can_remux = False
            reasons.append(f"Resolusi berbeda ({first.width}x{first.height} vs {info.width}x{info.height})")
        if info.video_codec != first.video_codec:
            can_remux = False
            reasons.append(f"Codec berbeda ({first.video_codec} vs {info.video_codec})")
        if info.pix_fmt != first.pix_fmt:
            can_remux = False
            reasons.append(f"Pixel format berbeda ({first.pix_fmt} vs {info.pix_fmt})")
        if abs(info.fps - first.fps) > 0.5:
            can_remux = False
            reasons.append(f"FPS berbeda ({first.fps} vs {info.fps})")
        if info.has_audio != first.has_audio:
            can_remux = False
            reasons.append("Sebagian video tidak memiliki stream audio")
        elif info.has_audio:
            if (
                info.audio_codec != first.audio_codec
                or info.sample_rate != first.sample_rate
                or info.channels != first.channels
            ):
                can_remux = False
                reasons.append("Parameter audio berbeda (codec/sample rate/channel)")

    dedup_reasons = list(dict.fromkeys(reasons))
    return MergeAnalysis(
        can_remux=can_remux,
        reasons=dedup_reasons,
        infos=infos,
        any_audio=any_audio,
        total_duration=round(sum(i.duration for i in infos), 3),
        rec_width=even_dimension(first.width),
        rec_height=even_dimension(first.height),
        rec_fps=first.fps if first.fps > 0 else 30.0,
    )


def merge_videos(
    paths: list[Path],
    dst_path: Path,
    *,
    mode: str = "auto",
    target_width: int | None = None,
    target_height: int | None = None,
    fps: float | None = None,
    crf: int = 20,
    preset: str = "veryfast",
    cancel_event: threading.Event | None = None,
    on_progress: Callable[[float, float], None] | None = None,
    on_log: Callable[[str], None] | None = None,
) -> str:
    """
    Merge MP4 files using PyAV.
    Returns the mode actually used ('remux' or 'reencode').
    """
    analysis = analyze_merge(paths)
    if mode not in {"auto", "remux", "reencode"}:
        mode = "auto"

    effective_mode = ("remux" if analysis.can_remux else "reencode") if mode == "auto" else mode
    if effective_mode == "remux" and not analysis.can_remux:
        effective_mode = "reencode"
        if on_log:
            on_log("Spesifikasi berbeda — otomatis beralih ke mode Re-encode PyAV.")

    if effective_mode == "remux":
        _merge_remux(paths, dst_path, analysis, cancel_event=cancel_event, on_progress=on_progress, on_log=on_log)
    else:
        tw = even_dimension(target_width or analysis.rec_width)
        th = even_dimension(target_height or analysis.rec_height)
        tfps = float(fps or analysis.rec_fps or 30.0)
        _merge_reencode(
            paths,
            dst_path,
            analysis,
            target_w=tw,
            target_h=th,
            target_fps=tfps,
            crf=crf,
            preset=preset,
            cancel_event=cancel_event,
            on_progress=on_progress,
            on_log=on_log,
        )

    return effective_mode


def _merge_remux(
    paths: list[Path],
    dst_path: Path,
    analysis: MergeAnalysis,
    *,
    cancel_event: threading.Event | None,
    on_progress: Callable[[float, float], None] | None,
    on_log: Callable[[str], None] | None,
) -> None:
    tmp_path = make_temp_path(dst_path)
    total_dur = max(0.01, analysis.total_duration)

    try:
        with av.open(str(paths[0]), mode="r") as probe0, av.open(
            str(tmp_path), mode="w", options={"movflags": "faststart"}
        ) as out:
            v0 = probe0.streams.video[0]
            ov = out.add_stream_from_template(v0)
            oa = out.add_stream_from_template(probe0.streams.audio[0]) if probe0.streams.audio else None
            out.start_encoding()

            v_offset = 0
            a_offset = 0
            last_v_dts: int | None = None
            last_a_dts: int | None = None

            for idx, (clip, info) in enumerate(zip(paths, analysis.infos), start=1):
                check_cancelled(cancel_event)
                if on_log:
                    on_log(f"[Merge Remux {idx}/{len(paths)}] {clip.name}")

                with av.open(str(clip), mode="r") as inp:
                    iv = inp.streams.video[0]
                    ia = inp.streams.audio[0] if (oa is not None and inp.streams.audio) else None
                    streams = [iv] + ([ia] if ia is not None else [])

                    min_v_dts: int | None = None
                    min_a_dts: int | None = None
                    max_v_end = v_offset
                    max_a_end = a_offset

                    for pkt in inp.demux(streams):
                        check_cancelled(cancel_event)
                        if pkt.dts is None:
                            continue

                        if pkt.stream.type == "video":
                            pkt.rescale_ts(ov.time_base)
                            if min_v_dts is None:
                                min_v_dts = pkt.dts
                            shift = v_offset - min_v_dts
                            new_dts = pkt.dts + shift
                            new_pts = (pkt.pts if pkt.pts is not None else pkt.dts) + shift
                            if last_v_dts is not None and new_dts <= last_v_dts:
                                bump = last_v_dts + 1 - new_dts
                                new_dts += bump
                                new_pts += bump
                            pkt.dts = new_dts
                            pkt.pts = max(new_dts, new_pts)
                            pkt.stream = ov
                            last_v_dts = pkt.dts
                            max_v_end = max(max_v_end, pkt.dts + max(1, pkt.duration or 1))

                            if on_progress and ov.time_base is not None:
                                on_progress(min(total_dur, float(pkt.pts * ov.time_base)), total_dur)
                        elif oa is not None:
                            pkt.rescale_ts(oa.time_base)
                            if min_a_dts is None:
                                min_a_dts = pkt.dts
                            shift = a_offset - min_a_dts
                            new_dts = pkt.dts + shift
                            new_pts = (pkt.pts if pkt.pts is not None else pkt.dts) + shift
                            if last_a_dts is not None and new_dts <= last_a_dts:
                                bump = last_a_dts + 1 - new_dts
                                new_dts += bump
                                new_pts += bump
                            pkt.dts = new_dts
                            pkt.pts = max(new_dts, new_pts)
                            pkt.stream = oa
                            last_a_dts = pkt.dts
                            max_a_end = max(max_a_end, pkt.dts + max(1, pkt.duration or 1024))

                        out.mux(pkt)

                    # Keep video and audio offsets aligned at clip boundaries
                    v_sec = float(max_v_end * ov.time_base) if ov.time_base else info.duration
                    a_sec = float(max_a_end * oa.time_base) if (oa is not None and oa.time_base) else v_sec
                    sync_sec = max(v_sec, a_sec)
                    v_offset = max(max_v_end, int(round(sync_sec / float(ov.time_base)))) if ov.time_base else max_v_end
                    if oa is not None and oa.time_base:
                        a_offset = max(max_a_end, int(round(sync_sec / float(oa.time_base))))

        if on_progress:
            on_progress(total_dur, total_dur)
        tmp_path.replace(dst_path)
    except BaseException:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise


def _merge_reencode(
    paths: list[Path],
    dst_path: Path,
    analysis: MergeAnalysis,
    *,
    target_w: int,
    target_h: int,
    target_fps: float,
    crf: int,
    preset: str,
    cancel_event: threading.Event | None,
    on_progress: Callable[[float, float], None] | None,
    on_log: Callable[[str], None] | None,
) -> None:
    tmp_path = make_temp_path(dst_path)
    total_dur = max(0.01, analysis.total_duration)
    fps_frac = Fraction(int(round(target_fps * 1000)), 1000)

    try:
        with av.open(str(tmp_path), mode="w", options={"movflags": "faststart"}) as out:
            ov = out.add_stream("libx264", rate=fps_frac)
            ov.width = target_w
            ov.height = target_h
            ov.pix_fmt = "yuv420p"
            ov.options = {"crf": str(crf), "preset": preset}

            oa = None
            if analysis.any_audio:
                oa = out.add_stream("aac", rate=48000)
                oa.layout = "stereo"
                oa.bit_rate = 128_000

            out.start_encoding()

            v_pts_cursor = 0
            a_sample_cursor = 0

            for idx, (clip, info) in enumerate(zip(paths, analysis.infos), start=1):
                check_cancelled(cancel_event)
                if on_log:
                    on_log(f"[Merge Re-encode {idx}/{len(paths)}] {clip.name}")

                with av.open(str(clip), mode="r") as inp:
                    iv = inp.streams.video[0]
                    ia = inp.streams.audio[0] if (oa is not None and inp.streams.audio) else None

                    graph = av.filter.Graph()
                    buf = graph.add_buffer(template=iv)
                    scale_f = graph.add(
                        "scale",
                        f"{target_w}:{target_h}:force_original_aspect_ratio=decrease",
                    )
                    pad_f = graph.add("pad", f"{target_w}:{target_h}:(ow-iw)/2:(oh-ih)/2:black")
                    sar_f = graph.add("setsar", "1")
                    fps_f = graph.add("fps", f"{float(fps_frac):.4f}")
                    fmt_f = graph.add("format", "yuv420p")
                    sink_f = graph.add("buffersink")

                    buf.link_to(scale_f)
                    scale_f.link_to(pad_f)
                    pad_f.link_to(sar_f)
                    sar_f.link_to(fps_f)
                    fps_f.link_to(fmt_f)
                    fmt_f.link_to(sink_f)
                    graph.configure()

                    resampler = av.AudioResampler(format="fltp", layout="stereo", rate=48000) if ia is not None else None
                    clip_v_frames = 0

                    def _drain_video() -> None:
                        nonlocal v_pts_cursor, clip_v_frames
                        while True:
                            try:
                                gf = sink_f.pull()
                            except (av.BlockingIOError, av.EOFError):
                                break
                            gf.pict_type = 0
                            gf.pts = v_pts_cursor
                            v_pts_cursor += 1
                            clip_v_frames += 1
                            for epkt in ov.encode(gf):
                                out.mux(epkt)
                            if on_progress and ov.time_base is not None:
                                on_progress(min(total_dur, float(v_pts_cursor * ov.time_base)), total_dur)

                    streams = [iv] + ([ia] if ia is not None else [])
                    for pkt in inp.demux(streams):
                        check_cancelled(cancel_event)
                        if pkt.dts is None:
                            continue
                        if pkt.stream.type == "video":
                            for frame in pkt.decode():
                                buf.push(frame)
                                _drain_video()
                        elif pkt.stream.type == "audio" and oa is not None and resampler is not None:
                            for aframe in pkt.decode():
                                for rf in resampler.resample(aframe):
                                    rf.pts = a_sample_cursor
                                    a_sample_cursor += rf.samples
                                    for epkt in oa.encode(rf):
                                        out.mux(epkt)

                    for frame in iv.decode(None):
                        buf.push(frame)
                        _drain_video()
                    buf.push(None)
                    _drain_video()

                    if oa is not None:
                        if resampler is not None:
                            for rf in resampler.resample(None):
                                rf.pts = a_sample_cursor
                                a_sample_cursor += rf.samples
                                for epkt in oa.encode(rf):
                                    out.mux(epkt)
                        else:
                            # Pad silent audio matching exact rendered video clip duration
                            clip_dur_sec = clip_v_frames / float(fps_frac) if clip_v_frames > 0 else info.duration
                            needed_samples = int(round(clip_dur_sec * 48000))
                            chunk = 1024
                            emitted = 0
                            while emitted < needed_samples:
                                cur = min(chunk, needed_samples - emitted)
                                silent = av.AudioFrame.from_ndarray(
                                    np.zeros((2, cur), dtype=np.float32),
                                    format="fltp",
                                    layout="stereo",
                                )
                                silent.sample_rate = 48000
                                silent.pts = a_sample_cursor
                                a_sample_cursor += cur
                                emitted += cur
                                for epkt in oa.encode(silent):
                                    out.mux(epkt)

                        # Keep audio cursor roughly synced to video cursor across clips
                        target_samples = int(round((v_pts_cursor / float(fps_frac)) * 48000))
                        if a_sample_cursor < target_samples:
                            diff = target_samples - a_sample_cursor
                            while diff > 0:
                                cur = min(1024, diff)
                                pad_af = av.AudioFrame.from_ndarray(
                                    np.zeros((2, cur), dtype=np.float32),
                                    format="fltp",
                                    layout="stereo",
                                )
                                pad_af.sample_rate = 48000
                                pad_af.pts = a_sample_cursor
                                a_sample_cursor += cur
                                diff -= cur
                                for epkt in oa.encode(pad_af):
                                    out.mux(epkt)

            for epkt in ov.encode(None):
                out.mux(epkt)
            if oa is not None:
                for epkt in oa.encode(None):
                    out.mux(epkt)

        if on_progress:
            on_progress(total_dur, total_dur)
        tmp_path.replace(dst_path)
    except BaseException:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise
