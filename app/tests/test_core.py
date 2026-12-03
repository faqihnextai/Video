"""Automated end-to-end verification tests for all app core modules and GUI."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

import av
import numpy as np

APP_DIR = Path(__file__).resolve().parent.parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from core.blur_detector import DetectionConfig, analyze_video_blur, payload_to_json  # noqa: E402
from core.compressor import (  # noqa: E402
    PROFILE_480,
    PROFILE_CRF,
    PROFILE_GIF_180,
    PROFILE_SIZE,
    batch_compress_videos,
    compress_single_video,
)
from core.cropper import batch_crop_videos  # noqa: E402
from core.merger import analyze_merge, merge_videos  # noqa: E402
from core.metadata import (  # noqa: E402
    apply_metadata_batch,
    export_metadata_table,
    import_metadata_table,
    read_mp4_metadata,
    write_mp4_metadata,
)
from core.video_io import grab_preview_frame, probe_video, scan_videos  # noqa: E402


def _make_sample_video(path: Path, width: int, height: int, duration_sec: float, with_audio: bool = True) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fps = 30
    frames = max(6, int(round(duration_sec * fps)))
    with av.open(str(path), mode="w", options={"movflags": "faststart"}) as out:
        vs = out.add_stream("libx264", rate=fps)
        vs.width = width
        vs.height = height
        vs.pix_fmt = "yuv420p"
        vs.options = {"preset": "ultrafast", "crf": "23"}

        aus = None
        if with_audio:
            aus = out.add_stream("aac", rate=48000)
            aus.layout = "stereo"

        for i in range(frames):
            img = np.full((height, width, 3), (i * 12) % 255, dtype=np.uint8)
            vf = av.VideoFrame.from_ndarray(img, format="rgb24")
            vf.pts = i
            for pkt in vs.encode(vf):
                out.mux(pkt)
        for pkt in vs.encode(None):
            out.mux(pkt)

        if aus is not None:
            audio_frames = max(1, int(round(duration_sec * 48000 / 1024)))
            for i in range(audio_frames):
                af = av.AudioFrame.from_ndarray(np.zeros((2, 1024), dtype=np.float32), format="fltp", layout="stereo")
                af.sample_rate = 48000
                af.pts = i * 1024
                for pkt in aus.encode(af):
                    out.mux(pkt)
            for pkt in aus.encode(None):
                out.mux(pkt)


class VideoAppCoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_scan_crop_metadata_merge_compress_and_gui_init(self) -> None:
        src_dir = self.root / "src"
        clip1 = src_dir / "ModA" / "vid1.mp4"
        clip2 = src_dir / "ModA" / "vid2.mp4"
        clip3 = src_dir / "ModB" / "vid3_small_noaudio.mp4"

        _make_sample_video(clip1, 1376, 736, 1.0, with_audio=True)
        _make_sample_video(clip2, 1376, 736, 1.0, with_audio=True)
        _make_sample_video(clip3, 640, 360, 0.8, with_audio=False)

        # 1. Scan & Preview Frame
        found = scan_videos([src_dir])
        self.assertEqual(len(found), 3)
        frame_img = grab_preview_frame(clip1, 0.2)
        self.assertEqual(frame_img.size, (1376, 736))

        # 2. Batch Crop (separate folder + in-place Recycle Bin replace)
        crop_out = self.root / "cropped"
        crop_res = batch_crop_videos(
            found,
            source_root=src_dir,
            output_root=crop_out,
            x=0,
            y=109,
            width=1376,
            height=626,
            preset="ultrafast",
            replace_original=False,
        )
        statuses = {r.source.name: r.status for r in crop_res}
        self.assertEqual(statuses["vid1.mp4"], "done")
        self.assertEqual(statuses["vid2.mp4"], "done")
        self.assertEqual(statuses["vid3_small_noaudio.mp4"], "skipped")

        cropped1 = crop_out / "ModA" / "vid1.mp4"
        info1 = probe_video(cropped1)
        self.assertEqual((info1.width, info1.height), (1376, 626))
        self.assertTrue(info1.has_audio)

        # Resume check: running again skips already cropped outputs
        crop_res2 = batch_crop_videos(
            [clip1],
            source_root=src_dir,
            output_root=crop_out,
            x=0,
            y=109,
            width=1376,
            height=626,
            overwrite=False,
            replace_original=False,
        )
        self.assertEqual(crop_res2[0].status, "skipped")

        # In-place crop check (same path & filename, old video sent to trash, re-running skips)
        crop_trashed: list[Path] = []

        def _fake_crop_trash(p: Path) -> None:
            crop_trashed.append(p)
            p.unlink()

        inplace_crop_clip = src_dir / "ModA" / "vid_inplace_crop.mp4"
        _make_sample_video(inplace_crop_clip, 1376, 736, 0.8, with_audio=True)
        in_res = batch_crop_videos(
            [inplace_crop_clip],
            source_root=src_dir,
            output_root=None,
            x=0,
            y=109,
            width=1376,
            height=626,
            preset="ultrafast",
            replace_original=True,
            trash_fn=_fake_crop_trash,
        )
        self.assertEqual(in_res[0].status, "done")
        self.assertEqual(in_res[0].output, inplace_crop_clip)
        self.assertEqual(crop_trashed, [inplace_crop_clip])
        self.assertEqual((probe_video(inplace_crop_clip).width, probe_video(inplace_crop_clip).height), (1376, 626))

        in_res_again = batch_crop_videos(
            [inplace_crop_clip],
            source_root=src_dir,
            output_root=None,
            x=0,
            y=109,
            width=1376,
            height=626,
            replace_original=True,
            trash_fn=_fake_crop_trash,
        )
        self.assertEqual(in_res_again[0].status, "skipped")

        # 3. Metadata (direct + CSV + Excel)
        write_mp4_metadata(clip1, {"title": "Old Game Title", "artist": "Microsoft Game DVR"}, clear_existing=True)
        self.assertEqual(read_mp4_metadata(clip1)["title"], "Old Game Title")

        xlsx_path = self.root / "meta.xlsx"
        csv_path = self.root / "meta.csv"
        export_metadata_table([clip1, clip2], xlsx_path, base_root=src_dir)
        export_metadata_table([clip1, clip2], csv_path, base_root=src_dir)
        self.assertTrue(xlsx_path.is_file())
        self.assertTrue(csv_path.is_file())

        rows_xlsx = import_metadata_table(xlsx_path, base_root=src_dir)
        rows_csv = import_metadata_table(csv_path, base_root=src_dir)
        self.assertEqual(len(rows_xlsx), 2)
        self.assertEqual(len(rows_csv), 2)

        rows_xlsx[0]["tags"]["title"] = "Judul Baru Excel"
        rows_xlsx[0]["tags"]["album"] = "ModA"
        rows_xlsx[0]["tags"]["artist"] = ""  # should be cleared
        ok_cnt, fail_cnt = apply_metadata_batch(rows_xlsx, force_clear_existing=True)
        self.assertEqual((ok_cnt, fail_cnt), (2, 0))
        read_after = read_mp4_metadata(clip1)
        self.assertEqual(read_after["title"], "Judul Baru Excel")
        self.assertEqual(read_after["album"], "ModA")
        self.assertEqual(read_after["artist"], "")

        # 4. Merge (auto -> remux for identical clips, reencode for mixed clips)
        cropped2 = crop_out / "ModA" / "vid2.mp4"
        analysis_same = analyze_merge([cropped1, cropped2])
        self.assertTrue(analysis_same.can_remux)
        merged_remux = self.root / "merged_remux.mp4"
        used1 = merge_videos([cropped1, cropped2], merged_remux, mode="auto")
        self.assertEqual(used1, "remux")
        m1_info = probe_video(merged_remux)
        self.assertGreater(m1_info.duration, 1.7)

        analysis_diff = analyze_merge([cropped1, clip3])
        self.assertFalse(analysis_diff.can_remux)
        merged_reenc = self.root / "merged_reencode.mp4"
        used2 = merge_videos([cropped1, clip3], merged_reenc, mode="auto", preset="ultrafast")
        self.assertEqual(used2, "reencode")
        m2_info = probe_video(merged_reenc)
        self.assertEqual((m2_info.width, m2_info.height), (1376, 626))
        self.assertTrue(m2_info.has_audio)
        self.assertGreater(m2_info.duration, 1.5)

        # 5. Compress profiles (easy-media-compress): separate folder + in-place Recycle Bin replace
        comp_out = self.root / "compressed"
        comp_res = batch_compress_videos(
            [clip3],
            source_root=src_dir,
            output_root=comp_out,
            profile=PROFILE_CRF,
            crf=30,
            preset="ultrafast",
            replace_original=False,
        )
        self.assertEqual(comp_res[0].status, "done")
        self.assertTrue((comp_out / "ModB" / "vid3_small_noaudio_compressed.mp4").is_file())

        trashed_paths: list[Path] = []

        def _fake_trash(p: Path) -> None:
            trashed_paths.append(p)
            p.unlink()

        inplace_clip = src_dir / "ModB" / "inplace_test.mp4"
        _make_sample_video(inplace_clip, 640, 360, 0.8, with_audio=True)
        replace_res = batch_compress_videos(
            [inplace_clip],
            source_root=src_dir,
            output_root=None,
            profile=PROFILE_CRF,
            crf=30,
            preset="ultrafast",
            replace_original=True,
            trash_fn=_fake_trash,
        )
        self.assertEqual(replace_res[0].status, "done")
        self.assertEqual(replace_res[0].output, inplace_clip)
        self.assertEqual(trashed_paths, [inplace_clip])
        self.assertTrue(inplace_clip.is_file())
        self.assertEqual(probe_video(inplace_clip).width, 640)

        size_dst = comp_out / "size_out.mp4"
        compress_single_video(clip1, size_dst, profile=PROFILE_SIZE, preset="ultrafast")
        self.assertTrue(size_dst.is_file())

        p480_dst = comp_out / "p480_out.mp4"
        compress_single_video(clip1, p480_dst, profile=PROFILE_480, crf=30, preset="ultrafast")
        p480_info = probe_video(p480_dst)
        self.assertEqual(p480_info.height, 480)

        gif_dst = comp_out / "anim_out.gif"
        compress_single_video(clip3, gif_dst, profile=PROFILE_GIF_180)
        self.assertTrue(gif_dst.is_file())
        self.assertGreater(gif_dst.stat().st_size, 200)

        # 6. Blur Automation (OCR + Template Matching + Time-Range JSON + MP4 comment)
        from PIL import Image, ImageDraw, ImageFont

        blur_vid = src_dir / "ModB" / "blur_test.mp4"
        tmpl_img_path = self.root / "badge.png"
        badge = Image.new("RGB", (60, 30), (30, 144, 255))
        ImageDraw.Draw(badge).rectangle([5, 5, 54, 24], fill=(255, 255, 255))
        badge.save(tmpl_img_path)

        with av.open(str(blur_vid), mode="w", options={"movflags": "faststart"}) as out:
            vs = out.add_stream("libx264", rate=10)
            vs.width, vs.height, vs.pix_fmt = 640, 360, "yuv420p"
            vs.options = {"preset": "ultrafast"}
            try:
                font = ImageFont.truetype("arial.ttf", 28)
            except OSError:
                font = ImageFont.load_default(size=28)
            for i in range(20):
                canvas = Image.new("RGB", (640, 360), (245, 245, 245))
                draw = ImageDraw.Draw(canvas)
                if i < 10:
                    draw.text((40, 50), "BAIDOWI MAGANG", fill=(0, 0, 0), font=font)
                else:
                    canvas.paste(badge, (500, 20))
                vf = av.VideoFrame.from_image(canvas)
                vf.pts = i
                for pkt in vs.encode(vf):
                    out.mux(pkt)
            for pkt in vs.encode(None):
                out.mux(pkt)

        blur_cfg = DetectionConfig(
            ocr_engine="winrt",
            sample_interval=0.5,
            detect_simrs_panels=False,
            detect_keywords=True,
            detect_regex=False,
            keywords=["baidowi"],
            template_paths=[tmpl_img_path],
            template_threshold=0.85,
        )
        blur_payload = analyze_video_blur(blur_vid, blur_cfg)
        self.assertEqual((blur_payload["baseWidth"], blur_payload["baseHeight"]), (640, 360))
        labels = [r["label"] for r in blur_payload["regions"]]
        self.assertIn("teks_baidowi", labels)
        self.assertIn("gambar_badge", labels)

        json_comment = payload_to_json(blur_payload)
        write_mp4_metadata(blur_vid, {"comment": json_comment}, clear_existing=False)
        self.assertEqual(read_mp4_metadata(blur_vid)["comment"], json_comment)

        # 7. GUI Window Construction Smoke Test (all 5 tabs, create & immediately destroy)
        from ui.app_window import VideoStudioApp

        gui = VideoStudioApp(workspace_root=src_dir)
        gui.root.update_idletasks()
        self.assertTrue(hasattr(gui, "tab_blur"))
        gui.root.destroy()


if __name__ == "__main__":
    unittest.main(verbosity=2)
