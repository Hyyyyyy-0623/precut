from __future__ import annotations

import unittest
from pathlib import Path

from precut.hub import _summary_of_project, create_hub_project, list_directories, list_hub_projects
from precut.media import init_project, load_library
from precut.review import stage1_approval_state
from precut.util import PreCutError, find_ffmpeg, now_iso, run_process, write_json, write_text
from tests.helpers import local_tempdir


class HubTests(unittest.TestCase):
    def test_directory_picker_lists_child_folders_and_video_counts(self) -> None:
        with local_tempdir() as name:
            root = Path(name)
            (root / "clips").mkdir()
            (root / "clips" / "ocean_test.mp4").write_bytes(b"")
            (root / "notes.txt").write_text("not a video", encoding="utf-8")
            (root / ".hidden").mkdir()
            info = list_directories(str(root), projects_root=root)
            self.assertEqual(info["path"], str(root.resolve()))
            self.assertEqual(info["direct_video_count"], 0)
            child = list_directories(str(root / "clips"), projects_root=root)
            self.assertEqual(child["direct_video_count"], 1)
            self.assertEqual([d["name"] for d in info["directories"]], ["clips"])
            self.assertEqual(info["parent"], str(root.resolve().parent))
            roots = list_directories("", projects_root=root)
            self.assertTrue(any(item["path"] == str(root.resolve()) for item in roots["roots"]))
            with self.assertRaises(PreCutError):
                list_directories(str(root / "missing"), projects_root=root)
            with self.assertRaises(PreCutError):
                list_directories(str(root / "notes.txt"), projects_root=root)

    def test_create_hub_project_is_stage_one_images_only(self) -> None:
        try:
            ffmpeg = find_ffmpeg()
        except PreCutError:
            self.skipTest("FFmpeg 不可用")
        with local_tempdir() as name:
            root = Path(name)
            source = root / "source"
            source.mkdir()
            projects = root / "projects"
            run_process(
                [
                    ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
                    "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=24:duration=2",
                    "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=2",
                    "-map", "0:v:0", "-map", "1:a:0", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "24",
                    "-pix_fmt", "yuv420p", "-r", "24", "-c:a", "aac", "-shortest", str(source / "ocean_test.mp4"),
                ]
            )
            created = create_hub_project(
                projects,
                {
                    "source": str(source),
                    "script": "## S01 | 海面 | 2s | 关键词：ocean, test\nOcean test shot.\n",
                    "name": "入口测试项目",
                    "recursive": True,
                    "settings": {"aspect": "16:9", "fps": 24, "bitrate": 800},
                },
            )
            project_dir = Path(created["project_dir"])
            self.assertEqual(project_dir.parent, projects.resolve())
            self.assertEqual(created["output_kind"], "images_only")
            self.assertEqual(created["shot_count"], 1)
            self.assertEqual(created["clip_count"], 1)
            self.assertEqual(created["action_count"], 1)
            state = created["state"]
            self.assertEqual(state["stage1"]["status"], "pending")
            self.assertFalse(state["stage1"]["effective"])
            self.assertEqual(state["current_stage"], 1)
            self.assertTrue((project_dir / "storyboard" / "image-storyboard.png").is_file())
            self.assertTrue((project_dir / "storyboard" / "storyboard.html").is_file())
            self.assertTrue((project_dir / "review" / "thumbs" / "S001.jpg").is_file())
            # Stage 1 must not have generated any video preview or final.
            self.assertFalse((project_dir / "review" / "animatic.mp4").exists())
            self.assertFalse((project_dir / "review" / "review_manifest.json").exists())
            self.assertFalse((project_dir / "review" / "poster.jpg").exists())
            self.assertTrue((project_dir / "actions" / "action_bank.json").is_file())
            self.assertEqual(state["actions"]["total_actions"], 1)
            self.assertTrue((project_dir / "actions" / "A0001" / "still.jpg").is_file())
            self.assertEqual(list((project_dir / "final").glob("*.mp4")), [])
            self.assertEqual(list((project_dir / "logs").glob("render_*.log")), [])
            lib = load_library(project_dir)
            self.assertEqual(lib["clips"][0]["filename"], "ocean_test.mp4")
            summaries = list_hub_projects(projects)
            self.assertEqual(len(summaries), 1)
            self.assertEqual(summaries[0]["current_stage"], 1)
            self.assertEqual(summaries[0]["stage1_status"], "pending")
            self.assertIn("阶段 1", summaries[0]["stage_label"])
            self.assertTrue(summaries[0]["thumbnail_url"])
            self.assertTrue(summaries[0]["can_open"])
            self.assertEqual(summaries[0]["build_state"], "ready")
            self.assertFalse((project_dir / "stage1_build.json").exists())
            self.assertFalse((project_dir / "actions" / "build_progress.json").exists())

    def test_summary_reports_live_progress_and_blocks_broken_open(self) -> None:
        with local_tempdir() as name:
            project = Path(name) / "building"
            init_project(project, name="准备中测试")
            summary = _summary_of_project(project)
            self.assertFalse(summary["can_open"])
            self.assertEqual(summary["build_state"], "incomplete")
            self.assertIn("还没有可打开", summary["open_hint"])
            write_json(
                project / "stage1_build.json",
                {"status": "building", "step": "scanning", "updated_at": now_iso(), "clips_total": 10, "clips_done": 3},
            )
            summary = _summary_of_project(project)
            self.assertEqual(summary["build_state"], "building")
            self.assertFalse(summary["can_open"])
            self.assertEqual(summary["build_progress"]["phase"], "scanning")
            self.assertEqual(summary["build_progress"]["clips_done"], 3)
            self.assertEqual(summary["build_progress"]["percent"], 30)
            self.assertIn("扫描素材", summary["stage_label"])
            write_json(
                project / "actions" / "build_progress.json",
                {"status": "building", "updated_at": now_iso(), "clips_total": 10, "clips_done": 5, "actions_done": 12},
            )
            summary = _summary_of_project(project)
            self.assertEqual(summary["build_progress"]["phase"], "actions")
            self.assertEqual(summary["build_progress"]["actions_done"], 12)
            self.assertEqual(summary["build_progress"]["percent"], 50)
            self.assertFalse(summary["can_open"])
            self.assertEqual(summary["build_state"], "building")

    def test_create_hub_project_validates_inputs_without_leaving_garbage(self) -> None:
        with local_tempdir() as name:
            root = Path(name)
            source = root / "source"
            source.mkdir()
            projects = root / "projects"
            cases = [
                {"source": str(root / "missing"), "script": "abc"},
                {"source": str(source), "script": "abc"},
                {"source": str(source), "script": "   "},
            ]
            for payload in cases:
                with self.assertRaises(PreCutError):
                    create_hub_project(projects, payload)
            self.assertFalse(projects.exists() and any(projects.iterdir()))


if __name__ == "__main__":
    unittest.main()
