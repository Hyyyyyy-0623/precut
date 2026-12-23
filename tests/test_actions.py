from __future__ import annotations

import unittest
from pathlib import Path

import numpy as np
from PIL import Image

from precut.actions import build_action_bank, detect_action_boundaries, ensure_action_bank
from precut.matching import rank_actions
from precut.media import annotate_library, init_project, load_library
from precut.util import PreCutError, find_ffmpeg, read_json, run_process, write_json
from tests.helpers import local_tempdir


def action(action_id: str, source_id: str, start: float, end: float, **extra) -> dict:
    base = {
        "id": action_id, "source_id": source_id, "clip_title": source_id, "filename": f"{source_id}.mp4",
        "index_in_clip": 1, "cut_in": start, "cut_out": end, "start": start, "end": end, "duration": end - start,
        "keyframe_time": (start + end) / 2, "still": f"actions/{action_id}/still.jpg",
        "description": "", "annotation_tags": [], "auto_tags": [], "tags": [], "label_status": "annotated",
        "cut_source": "annotated_boundaries", "visual": {"brightness": 0.5, "warmth": 0.0, "saturation": 0.4, "dominant_colors": []},
        "motion": {"mean": 0.01, "peak": 0.02, "level": "中等运动", "relative": 0.5}, "clip_tags": [], "clip_description": "",
    }
    base.update(extra)
    return base


class ActionBankTests(unittest.TestCase):
    def test_detect_action_boundaries_finds_quiet_valleys(self) -> None:
        fps = 8.0
        n = 48
        times = np.arange(n, dtype=np.float32) / fps
        motion = np.full(n, 0.03, dtype=np.float32)
        motion[(times >= 1.7) & (times < 2.5)] = 0.001
        motion[(times >= 4.3) & (times < 5.1)] = 0.001
        features = {
            "fps": fps, "times": times, "motion_smooth": motion,
            "hist_diff": np.zeros(n, dtype=np.float32),
        }
        bounds = detect_action_boundaries(features, 6.0, min_action=0.6, max_action=8.0)
        self.assertEqual(bounds[0], 0.0)
        self.assertAlmostEqual(bounds[-1], 6.0, places=2)
        self.assertTrue(any(1.6 < b < 2.7 for b in bounds[1:-1]), bounds)
        self.assertTrue(any(4.2 < b < 5.2 for b in bounds[1:-1]), bounds)
        self.assertGreaterEqual(len(bounds), 4)
        self.assertGreaterEqual(len(bounds) - 1, 3)
        self.assertTrue(all(bounds[i + 1] - bounds[i] >= 0.35 for i in range(len(bounds) - 1)))

    def test_detect_action_boundaries_requires_visible_difference(self) -> None:
        fps = 8.0
        n = 64
        times = np.arange(n, dtype=np.float32) / fps
        frames = np.full((n, 54, 96, 3), 120, dtype=np.uint8)
        frames[32:] = 124  # a tiny change that must not create a new still
        motion = np.full(n, 0.03, dtype=np.float32)
        motion[(times >= 2.5) & (times < 5.0)] = 0.001
        features = {
            "fps": fps, "times": times, "motion_smooth": motion,
            "hist_diff": np.zeros(n, dtype=np.float32), "frames": frames,
            "hist": np.zeros((n, 3, 8), dtype=np.float32),
            "brightness": np.full(n, 0.5, dtype=np.float32),
        }
        bounds = detect_action_boundaries(features, 8.0, min_action=1.0, max_action=8.0, min_visual_diff=0.10)
        self.assertEqual(bounds, [0.0, 8.0])
        # A clear visual change near the same valley is accepted.
        frames[32:] = 220
        bounds2 = detect_action_boundaries(features, 8.0, min_action=1.0, max_action=8.0, min_visual_diff=0.10)
        self.assertTrue(any(3.5 < b < 4.5 for b in bounds2[1:-1]), bounds2)

    @staticmethod
    def _make_clip(source: Path, name: str = "action.mp4", duration: float = 2.0) -> None:
        run_process(
            [
                find_ffmpeg(), "-hide_banner", "-loglevel", "error", "-y",
                "-f", "lavfi", "-i", f"testsrc2=size=320x180:rate=12:duration={duration}",
                "-c:v", "libx264", "-preset", "ultrafast", "-crf", "24", "-pix_fmt", "yuv420p", "-r", "12",
                str(source / name),
            ]
        )

    def test_build_action_bank_saves_complete_action_units_and_stills(self) -> None:
        try:
            find_ffmpeg()
        except PreCutError:
            self.skipTest("FFmpeg 不可用")
        with local_tempdir() as name:
            root = Path(name)
            source = root / "source"
            source.mkdir()
            self._make_clip(source, "action.mp4", 2.0)
            project = root / "project"
            init_project(project, source_dir=source, name="动作测试")
            annotate_library(
                project,
                {"clips": [{"filename": "action.mp4", "segments": [
                    {"start": 0.0, "end": 1.0, "description": "先抬手", "tags": ["抬手", "开始"]},
                    {"start": 1.0, "end": 2.0, "description": "转身跑开", "tags": ["转身", "奔跑"]},
                ]}]},
            )
            bank = build_action_bank(project)
            self.assertEqual(bank["total_actions"], 2)
            self.assertEqual(bank["labeled_action_count"], 2)
            self.assertEqual([a["id"] for a in bank["actions"]], ["A0001", "A0002"])
            first, second = bank["actions"]
            self.assertEqual((first["cut_in"], first["cut_out"]), (0.0, 1.0))
            self.assertEqual((second["cut_in"], second["cut_out"]), (1.0, 2.0))
            self.assertEqual(first["tags"][:2], ["抬手", "开始"])
            self.assertTrue(first["auto_tags"])
            self.assertEqual(first["cut_source"], "annotated_boundaries")
            for item in bank["actions"]:
                self.assertTrue(item["still"])
                self.assertTrue((project / item["still"]).is_file())
                self.assertTrue((project / item["still_start"]).is_file())
                self.assertTrue((project / item["still_end"]).is_file())
                self.assertTrue((project / item["strip"]).is_file())
                with Image.open(project / item["still"]) as im:
                    self.assertEqual(im.size, (640, 360))
                self.assertEqual(item["duration"], 1.0)
            self.assertTrue((project / "actions" / "action_bank.html").is_file())
            bank_html = (project / "actions" / "action_bank.html").read_text(encoding="utf-8")
            self.assertIn('src="A0001/still.jpg"', bank_html)
            self.assertNotIn('src="actions/A0001/still.jpg"', bank_html)
            self.assertTrue((project / "actions" / "action_bank.csv").is_file())
            self.assertTrue((project / "actions" / "action_bank.json").is_file())
            library = load_library(project)
            self.assertEqual(library["clips"][0]["action_count"], 2)
            # Stage 1's action bank never renders video.
            self.assertFalse((project / "review" / "animatic.mp4").exists())
            self.assertFalse((project / "review" / "review_manifest.json").exists())
            self.assertEqual(list((project / "final").glob("*.mp4")), [])
            self.assertEqual(list((project / "logs").glob("render_*.log")), [])
            # Ensure reuses identical signature; a semantic annotation edit invalidates it.
            again = ensure_action_bank(project)
            self.assertEqual(again["total_actions"], 2)
            library = load_library(project)
            library["clips"][0]["segments"][1]["description"] = "转身快速跑开"
            write_json(project / "library.json", library)
            rebuilt = ensure_action_bank(project)
            self.assertEqual(rebuilt["actions"][1]["description"], "转身快速跑开")

    def test_unannotated_clip_still_gets_action_units_and_cut_points(self) -> None:
        try:
            find_ffmpeg()
        except PreCutError:
            self.skipTest("FFmpeg 不可用")
        with local_tempdir() as name:
            root = Path(name)
            source = root / "source"
            source.mkdir()
            self._make_clip(source, "moving.mp4", 2.0)
            project = root / "project"
            init_project(project, source_dir=source, name="自动动作测试")
            bank = build_action_bank(project)
            self.assertGreaterEqual(bank["total_actions"], 1)
            self.assertEqual(bank["actions"][0]["cut_in"], 0.0)
            self.assertAlmostEqual(bank["actions"][-1]["cut_out"], 2.0, places=1)
            for item in bank["actions"]:
                self.assertEqual(item["cut_source"], "auto_motion_scene")
                self.assertEqual(item["label_status"], "unlabeled")
                self.assertTrue((project / item["still"]).is_file())
                self.assertTrue(item["auto_tags"])
            self.assertEqual(bank["labeled_action_count"], 0)

    def test_rank_actions_uses_action_boundaries_and_visual_attributes(self) -> None:
        actions = [
            action("A0001", "M001", 0.0, 2.0, description="清晨城市的第一束光", annotation_tags=["城市", "清晨"], tags=["城市", "清晨"]),
            action("A0002", "M001", 2.0, 4.5, description="雨夜霓虹下撑着雨伞走过水洼", annotation_tags=["雨夜", "雨伞", "霓虹"], tags=["雨夜", "雨伞", "霓虹"]),
        ]
        bank = {"actions": actions}
        library = {"clips": [{"id": "M001", "title": "街景", "filename": "street.mp4", "tags": [], "description": "", "has_audio": False, "duration": 4.5}]}
        ranked = rank_actions(bank, library, text="雨夜霓虹下，雨伞从倒影上走过", keywords=["雨夜", "霓虹", "雨伞"], target_duration=2.5)
        self.assertEqual(ranked[0]["action_id"], "A0002")
        self.assertEqual((ranked[0]["source_in"], ranked[0]["source_out"]), (2.0, 4.5))
        self.assertGreater(ranked[0]["score"], ranked[1]["score"])
        self.assertIn("action_id", ranked[0])
        # Identical text metadata, different measured light/temperature: the
        # visual cue should break the tie in favour of the warm, bright action.
        warm = action("A1001", "M010", 0.0, 2.0, description="晨光铺满窗边", annotation_tags=["晨光", "温暖", "金色"], tags=["晨光", "温暖", "金色"], visual={"brightness": 0.74, "warmth": 0.18, "saturation": 0.55, "dominant_colors": ["橙色"]})
        cool = action("A1002", "M011", 0.0, 2.0, description="晨光铺满窗边", annotation_tags=["晨光", "温暖", "金色"], tags=["晨光", "温暖", "金色"], visual={"brightness": 0.2, "warmth": -0.12, "saturation": 0.34, "dominant_colors": ["蓝色"]})
        lib = {"clips": [
            {"id": "M010", "title": "暖窗", "filename": "warm.mp4", "tags": [], "description": "", "has_audio": False, "duration": 2.0},
            {"id": "M011", "title": "冷窗", "filename": "cool.mp4", "tags": [], "description": "", "has_audio": False, "duration": 2.0},
        ]}
        ranked2 = rank_actions({"actions": [warm, cool]}, lib, text="温暖的晨光，金色光晕", keywords=["晨光", "温暖", "金色"], target_duration=2.0)
        self.assertEqual(ranked2[0]["action_id"], "A1001")
        self.assertGreater(ranked2[0]["score"], ranked2[1]["score"])
        self.assertTrue(any("画面属性" in reason for reason in ranked2[0]["reasons"]))
        # Reuse preferences are explicit and do not change the action boundary.
        again = rank_actions({"actions": [warm, cool]}, lib, text="温暖的晨光", keywords=["晨光", "温暖"], target_duration=2.0, used_action_ids={"A1001"})
        self.assertEqual(again[0]["action_id"], "A1002")
        self.assertGreater(next(item for item in again if item["action_id"] == "A1001")["reuse_penalty"], 0)


if __name__ == "__main__":
    unittest.main()
