from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from precut.docgen import write_storyboard_documents
from precut.matching import build_storyboard
from precut.media import annotate_library, init_project, load_library, scan_source, validate_settings
from precut.render import build_filtergraph, extract_shot_thumbs, render_final, render_preview_mp4, verify_final
from precut.review import approval_state, publish_review, record_decision, record_stage1_decision, stage1_approval_state
from precut.scriptparse import parse_script, write_script
from precut.util import PreCutError, find_ffmpeg, find_ffprobe, read_json, run_process, write_json
from tests.helpers import local_tempdir


def blank_clip(tmp: Path, name: str, *, duration: float = 10.0) -> dict:
    path = tmp / name
    path.write_bytes(b"not a real video")
    return {
        "id": "M001" if name == "a.mp4" else "M002",
        "title": name,
        "filename": name,
        "path": str(path),
        "duration": duration,
        "has_audio": True,
        "description": "",
        "tags": [],
        "segments": [{"id": f"{('M001' if name == 'a.mp4' else 'M002')}-S01", "start": 0.0, "end": duration, "description": "", "tags": []}],
    }


class RenderGraphTests(unittest.TestCase):
    def test_filtergraph_contains_speed_focus_audio_and_transitions(self) -> None:
        with local_tempdir() as name:
            tmp = Path(name)
            library = {"clips": [blank_clip(tmp, "a.mp4"), blank_clip(tmp, "b.mp4")]}
            settings = validate_settings({"width": 1280, "height": 720, "fps": 30, "video_bitrate_kbps": 4000})
            board = {
                "settings": settings,
                "shots": [
                    {"id": "S001", "source_id": "M001", "source_in": 1.0, "source_out": 3.0, "speed": 1.25, "duration": 1.6, "audio": True, "framing": {"mode": "blur_pad", "focus_x": 0.5, "focus_y": 0.5}},
                    {"id": "S002", "source_id": "M002", "source_in": 0.0, "source_out": 2.0, "speed": 1.0, "duration": 2.0, "audio": False, "framing": {"mode": "crop", "focus_x": 0.25, "focus_y": 0.75}},
                ],
            }
            graph, inputs = build_filtergraph(board, library, width=1280, height=720, fps=30, keep_audio=True)
            self.assertEqual([p.name for p in inputs], ["a.mp4", "b.mp4"])
            self.assertIn("trim=start=1:end=3", graph)
            self.assertIn("setpts=(PTS-STARTPTS)/1.25", graph)
            self.assertIn("fps=30", graph)
            self.assertIn("boxblur=", graph)
            self.assertIn("overlay=(W-w)/2:(H-h)/2", graph)
            self.assertIn("crop=1280:720:(iw-1280)*0.25", graph)
            self.assertIn("atempo=1.25", graph)
            self.assertIn("anullsrc=r=48000:cl=stereo,atrim=duration=2", graph)
            self.assertIn("concat=n=2:v=1:a=1[vout][aout]", graph)
            muted_graph, _ = build_filtergraph(board, library, width=640, height=360, fps=24, keep_audio=False)
            self.assertNotIn("[0:a:0]", muted_graph)
            self.assertNotIn("atempo", muted_graph)
            self.assertEqual(muted_graph.count("anullsrc"), 2)
            self.assertIn("fps=24", muted_graph)

    def test_graph_errors_when_source_missing(self) -> None:
        with local_tempdir() as name:
            tmp = Path(name)
            library = {"clips": [blank_clip(tmp, "a.mp4")]}
            board = {"shots": [{"id": "S001", "source_id": "M999", "source_in": 0, "source_out": 1, "speed": 1, "duration": 1}]}
            with self.assertRaises(PreCutError):
                build_filtergraph(board, library, width=640, height=360, fps=24)
            Path(library["clips"][0]["path"]).unlink()
            board["shots"][0]["source_id"] = "M001"
            with self.assertRaises(PreCutError):
                build_filtergraph(board, library, width=640, height=360, fps=24)

    def test_verify_missing_file_raises(self) -> None:
        with local_tempdir() as name:
            with self.assertRaises(PreCutError):
                verify_final(Path(name) / "missing.mp4")


class PipelineIntegrationTests(unittest.TestCase):
    def test_scan_annotate_script_match_preview_approve_final_verify(self) -> None:
        try:
            ffmpeg = find_ffmpeg()
            find_ffprobe()
        except PreCutError:
            self.skipTest("FFmpeg/FFprobe 不可用，跳过真实编码集成测试")
        with local_tempdir() as name:
            root = Path(name)
            source = root / "source"
            source.mkdir()
            for idx, color in enumerate(["#c0392b", "#2471a3"], start=1):
                clip = source / f"color_{idx}.mp4"
                run_process(
                    [
                        ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
                        "-f", "lavfi", "-i", f"testsrc2=size=640x360:rate=24:duration=4,drawbox=x=0:y=0:w=iw:h=ih:color={color}@0.25:t=fill",
                        "-f", "lavfi", "-i", f"sine=frequency={440 * idx}:sample_rate=48000:duration=4",
                        "-map", "0:v:0", "-map", "1:a:0", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "22",
                        "-pix_fmt", "yuv420p", "-r", "24", "-c:a", "aac", "-b:a", "128k", "-shortest", str(clip),
                    ]
                )
            project = root / "project"
            init_project(
                project,
                source_dir=source,
                name="集成测试",
                settings={"width": 640, "height": 360, "fps": 24, "video_bitrate_kbps": 1200, "audio_bitrate_kbps": 128},
            )
            library = load_library(project)
            self.assertEqual(len(library["clips"]), 2)
            for clip in library["clips"]:
                self.assertAlmostEqual(clip["duration"], 4.0, places=1)
                self.assertTrue((project / clip["thumb"]).is_file())
                self.assertTrue((project / clip["contact_sheet"]).is_file())
            annotate_library(
                project,
                {
                    "clips": [
                        {"filename": "color_1.mp4", "title": "红色画面", "description": "红色暖光和转动的测试图案", "tags": ["红色", "暖色"], "segments": [{"start": 0, "end": 2, "description": "红色暖光", "tags": ["红色", "暖色"]}, {"start": 2, "end": 4, "description": "红色暖光", "tags": ["红色", "暖色"]}]},
                        {"filename": "color_2.mp4", "title": "蓝色画面", "description": "蓝色冷光和转动的测试图案", "tags": ["蓝色", "冷色"], "segments": [{"start": 0, "end": 2, "description": "蓝色冷光", "tags": ["蓝色", "冷色"]}, {"start": 2, "end": 4, "description": "蓝色冷光", "tags": ["蓝色", "冷色"]}]},
                    ]
                },
            )
            annotated = load_library(project)
            self.assertEqual(sum(1 for c in annotated["clips"] if c["annotation_status"] == "annotated"), 2)
            script = parse_script("## S01 | 红色 | 2s | 关键词：红色, 暖色\n红色暖光。\n## S02 | 蓝色 | 2s | 关键词：蓝色, 冷色\n蓝色冷光。\n")
            write_script(project, "## S01 | 红色 | 2s | 关键词：红色, 暖色\n红色暖光。\n## S02 | 蓝色 | 2s | 关键词：蓝色, 冷色\n蓝色冷光。\n")
            storyboard = build_storyboard(project, script=script)
            self.assertEqual(len(storyboard["shots"]), 2)
            self.assertEqual(storyboard["summary"]["weak_count"], 0)
            self.assertEqual({s["source_id"] for s in storyboard["shots"]}, {"M001", "M002"})
            write_json(project / "storyboard" / "storyboard.json", storyboard)
            extract_shot_thumbs(project, storyboard, annotated)
            self.assertTrue((project / "review" / "thumbs" / "S001.jpg").is_file())
            write_storyboard_documents(project)
            self.assertTrue((project / "storyboard" / "image-storyboard.png").is_file())
            self.assertEqual(stage1_approval_state(project)["status"], "pending")
            self.assertFalse((project / "review" / "animatic.mp4").exists())
            # Stage 1 is image-only: the video renderer refuses to run before confirmation.
            with self.assertRaises(PreCutError):
                render_preview_mp4(project)
            self.assertFalse((project / "review" / "animatic.mp4").exists())
            confirm_stage1 = record_stage1_decision(project, reviewer="阶段1自动测试审阅人", note="只用于自动化验证，不是真实用户")
            self.assertTrue(confirm_stage1["effective"])
            self.assertFalse((project / "review" / "animatic.mp4").exists())
            info = render_preview_mp4(project)
            self.assertTrue(Path(info["path"]).is_file())
            manifest = publish_review(project, info)
            self.assertEqual(manifest["stage1_sha256"], confirm_stage1["receipt_sha256"])
            self.assertTrue((project / "review" / "review_manifest.json").is_file())
            self.assertEqual(approval_state(project)["status"], "pending")
            self.assertFalse(Path(info["path"]).stat().st_size == 0)
            state = record_decision(project, decision="approved", reviewer="集成测试审阅人", note="只用于自动化验证")
            self.assertEqual(state["status"], "approved")
            result = render_final(project, approval=state["record"])
            self.assertTrue(result["ok"], result.get("checks"))
            self.assertAlmostEqual(result["duration"], 4.0, delta=0.16)
            self.assertEqual(result["video"]["width"], 640)
            self.assertEqual(result["video"]["height"], 360)
            self.assertEqual(result["video"]["codec"], "h264")
            self.assertEqual(result["video"]["pix_fmt"], "yuv420p")
            self.assertEqual(result["audio"]["codec"], "aac")
            self.assertEqual(result["audio"]["channels"], 2)
            self.assertTrue((project / "final" / "verification.json").is_file())
            self.assertTrue((project / "final" / "final_report.md").is_file())
            second = verify_final(Path(result["file"]), expected_duration=4.0, settings=json_settings(project))
            self.assertTrue(second["ok"])


def json_settings(project: Path) -> dict:
    return validate_settings(read_json(project / "project.json")["settings"])


if __name__ == "__main__":
    unittest.main()
