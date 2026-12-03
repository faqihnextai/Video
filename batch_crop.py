"""
Sequential batch video cropper using FFmpeg & FFprobe.

Default crop: 1376x626 @ (x=0, y=109)
Processes videos one by one (light on CPU), preserves folder structure
into a separate output directory (safe, non-destructive), and supports resume.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

DEFAULT_CROP_W = 1376
DEFAULT_CROP_H = 626
DEFAULT_CROP_X = 0
DEFAULT_CROP_Y = 109

VIDEO_EXTENSIONS = {".mp4", ".mkv", ".mov", ".webm", ".avi", ".m4v"}
SKIP_DIRS = {"Server", ".git", "__pycache__", "Video_Cropped"}


def probe_video(file_path: Path) -> dict | None:
    """Inspect video resolution and audio presence using ffprobe."""
    cmd = [
        "ffprobe",
        "-v",
        "quiet",
        "-print_format",
        "json",
        "-show_streams",
        str(file_path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if res.returncode != 0:
        return None

    try:
        data = json.loads(res.stdout)
    except json.JSONDecodeError:
        return None

    streams = data.get("streams", [])
    video_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    if not video_stream:
        return None

    audio_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)
    return {
        "width": int(video_stream.get("width", 0)),
        "height": int(video_stream.get("height", 0)),
        "has_audio": audio_stream is not None,
        "audio_codec": str(audio_stream.get("codec_name", "")) if audio_stream else "",
    }


def collect_videos(source_root: Path) -> list[Path]:
    """Recursively collect video files while excluding Server and hidden folders."""
    videos: list[Path] = []
    for path in sorted(source_root.rglob("*")):
        if not path.is_file():
            continue
        if path.suffix.lower() not in VIDEO_EXTENSIONS:
            continue
        rel_parts = path.relative_to(source_root).parts
        if any(part in SKIP_DIRS or part.startswith(".") for part in rel_parts):
            continue
        videos.append(path)
    return videos


def crop_single_video(
    src_path: Path,
    dst_path: Path,
    crop_w: int,
    crop_h: int,
    crop_x: int,
    crop_y: int,
    crf: int,
    preset: str,
    info: dict,
) -> tuple[bool, str]:
    """Crop a single video atomically via a temporary output file."""
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dst_path.with_name(f".tmp_{dst_path.stem}.mp4")
    if tmp_path.exists():
        tmp_path.unlink()

    cmd = [
        "ffmpeg",
        "-nostdin",
        "-y",
        "-i",
        str(src_path),
        "-vf",
        f"crop={crop_w}:{crop_h}:{crop_x}:{crop_y}",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-crf",
        str(crf),
        "-preset",
        preset,
    ]

    if info["has_audio"]:
        if info["audio_codec"] == "aac":
            cmd.extend(["-c:a", "copy"])
        else:
            cmd.extend(["-c:a", "aac", "-b:a", "128k"])
    else:
        cmd.append("-an")

    cmd.extend(["-movflags", "+faststart", str(tmp_path)])

    try:
        res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
        if res.returncode != 0 or not tmp_path.exists() or tmp_path.stat().st_size == 0:
            if tmp_path.exists():
                tmp_path.unlink()
            err_tail = "\n".join(res.stderr.strip().splitlines()[-8:])
            return False, err_tail or "FFmpeg gagal memproses file."

        tmp_path.replace(dst_path)
        return True, ""
    except KeyboardInterrupt:
        if tmp_path.exists():
            tmp_path.unlink()
        raise


def format_duration(seconds: float) -> str:
    mins, secs = divmod(int(seconds), 60)
    hrs, mins = divmod(mins, 60)
    if hrs > 0:
        return f"{hrs}j {mins}m {secs}d"
    if mins > 0:
        return f"{mins}m {secs}d"
    return f"{seconds:.1f}d"


def main() -> int:
    default_source = Path(__file__).resolve().parent
    default_output = default_source.parent / "Video_Cropped"

    parser = argparse.ArgumentParser(description="Batch crop video berurutan menggunakan FFmpeg.")
    parser.add_argument("--source", type=Path, default=default_source, help="Folder sumber video.")
    parser.add_argument("--output", type=Path, default=default_output, help="Folder hasil video crop.")
    parser.add_argument("--width", type=int, default=DEFAULT_CROP_W, help="Lebar crop (default: 1376).")
    parser.add_argument("--height", type=int, default=DEFAULT_CROP_H, help="Tinggi crop (default: 626).")
    parser.add_argument("--x", type=int, default=DEFAULT_CROP_X, help="Koordinat X kiri (default: 0).")
    parser.add_argument("--y", type=int, default=DEFAULT_CROP_Y, help="Koordinat Y atas (default: 109).")
    parser.add_argument("--crf", type=int, default=20, help="Kualitas CRF x264 (default: 20).")
    parser.add_argument("--preset", default="veryfast", help="Preset x264 (default: veryfast).")
    parser.add_argument("--limit", type=int, default=0, help="Batasi jumlah video untuk uji coba (0 = semua).")
    parser.add_argument("--overwrite", action="store_true", help="Proses ulang meski file output sudah ada.")
    parser.add_argument("--dry-run", action="store_true", help="Simulasi tanpa memproses video.")
    args = parser.parse_args()

    source_root = args.source.resolve()
    output_root = args.output.resolve()

    if not source_root.is_dir():
        print(f"[ERROR] Folder sumber tidak ditemukan: {source_root}")
        return 1

    if args.width % 2 != 0 or args.height % 2 != 0:
        print("[ERROR] Lebar dan tinggi crop harus angka genap untuk H.264.")
        return 1

    videos = collect_videos(source_root)
    if args.limit > 0:
        videos = videos[: args.limit]

    total = len(videos)
    print(f"Sumber  : {source_root}")
    print(f"Output  : {output_root}")
    print(f"Crop    : {args.width}x{args.height} @ ({args.x}, {args.y})")
    print(f"Jumlah  : {total} video (mode berurutan / 1 per 1)")
    print("-" * 60)

    if total == 0:
        print("Tidak ada file video ditemukan.")
        return 0

    done_count = 0
    skip_count = 0
    fail_count = 0
    started_all = time.monotonic()

    try:
        for idx, src_path in enumerate(videos, start=1):
            rel = src_path.relative_to(source_root)
            dst_path = (output_root / rel).with_suffix(".mp4")

            if dst_path.exists() and dst_path.stat().st_size > 0 and not args.overwrite:
                print(f"[{idx}/{total}] SKIP (sudah ada) : {rel}")
                skip_count += 1
                continue

            info = probe_video(src_path)
            if not info:
                print(f"[{idx}/{total}] SKIP (gagal probe): {rel}")
                fail_count += 1
                continue

            if info["width"] < args.x + args.width or info["height"] < args.y + args.height:
                print(
                    f"[{idx}/{total}] SKIP (resolusi {info['width']}x{info['height']} "
                    f"lebih kecil dari target crop): {rel}"
                )
                skip_count += 1
                continue

            if args.dry_run:
                print(f"[{idx}/{total}] DRY-RUN ({info['width']}x{info['height']} -> {args.width}x{args.height}): {rel}")
                done_count += 1
                continue

            t0 = time.monotonic()
            print(f"[{idx}/{total}] Memproses: {rel} ...", end="", flush=True)
            ok, err = crop_single_video(
                src_path=src_path,
                dst_path=dst_path,
                crop_w=args.width,
                crop_h=args.height,
                crop_x=args.x,
                crop_y=args.y,
                crf=args.crf,
                preset=args.preset,
                info=info,
            )
            elapsed = time.monotonic() - t0
            if ok:
                src_mb = src_path.stat().st_size / (1024 * 1024)
                dst_mb = dst_path.stat().st_size / (1024 * 1024)
                print(f" OK ({elapsed:.1f}s | {src_mb:.2f} MB -> {dst_mb:.2f} MB)")
                done_count += 1
            else:
                print(f" GAGAL ({elapsed:.1f}s)\n    {err}")
                fail_count += 1
    except KeyboardInterrupt:
        print("\n[DIBATALKAN] Proses dihentikan oleh pengguna. File yang sudah selesai tetap aman.")

    total_time = format_duration(time.monotonic() - started_all)
    print("-" * 60)
    print(f"Selesai dalam {total_time} | Berhasil: {done_count} | Dilewati: {skip_count} | Gagal: {fail_count}")
    return 0 if fail_count == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
