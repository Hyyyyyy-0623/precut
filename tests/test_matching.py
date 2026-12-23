from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path

from precut.matching import (
    _score_candidate,
    build_storyboard,
    normalize_storyboard,
    rank_candidates,
    recompute_timeline,
    save_manual_edit,
)
from precut.media import validate_settings
from precut.scriptparse import parse_script
from precut.util import PreCutError, read_json, write_json
from tests.helpers import local_tempdir


ROOT = Path(__file__).resolve().parent.parent
DEMO_MANIFEST = ROOT / "examples" / "demo_media_manifest.json"
DEMO_SCRIPT = ROOT / "examples" / "demo_script.md"


def settings() -> dict:
    return validate_settings({"width": 1280, "height": 720, "fps": 30, "video_bitrate_kbps": 4000})


def make_clip(clip_id: str, filename: str, *, duration: float = 8.0, segments=None, tags=None, title=None) -> dict:
    return {
        "id": clip_id,
        "title": title or filename,
        "filename": filename,
        "path": str(Path(tempfile.gettempdir()) / filename),
        "duration": duration,
        "has_audio": True,
        "description": "",
        "tags": tags or [],
        "segments": segments or [{"id": f"{clip_id}-S01", "start": 0.0, "end": duration, "description": "", "tags": tags or []}],
    }


def demo_library() -> dict:
    manifest = json.loads(DEMO_MANIFEST.read_text(encoding="utf-8"))
    clips = []
    for i, clip in enumerate(manifest["clips"], start=1):
        clips.append(make_clip(f"M{i:03d}", clip["filename"], duration=8.0, title=clip["title"], tags=clip["tags"], segments=clip["segments"]))
    return {"clips": clips}


def make_project(tmp: Path, clips: list[dict], *, name: str = "测试项目") -> Path:
    project = {
        "schema_version": 1,
        "tool": "PreCut",
        "version": "1.0.0",
        "name": name,
        "created_at": "2026-01-01T00:00:00+00:00",
        "updated_at": "2026-01-01T00:00:00+00:00",
        "source_dirs": [],
        "recursive": True,
        "settings": settings(),
    }
    write_json(tmp / "project.json", project)
    write_json(tmp / "library.json", {"schema_version": 1, "clips": clips})
    return tmp


class MatchingTests(unittest.TestCase):
    def test_rank_candidates_matches_chinese_visual_metadata(self) -> None:
        clips = [
            make_clip("M001", "rain.mp4", tags=["雨夜", "霓虹", "雨伞", "倒影"], segments=[{"id": "M001-S01", "start": 0.0, "end": 2.5, "description": "雨夜的霓虹街角", "tags": ["雨夜", "霓虹", "雨伞"]}]),
            make_clip("M002", "coffee.mp4", tags=["咖啡", "书桌", "蒸汽"], segments=[{"id": "M002-S01", "start": 0.0, "end": 4.0, "description": "晨间咖啡", "tags": ["咖啡", "蒸汽"]}]),
        ]
        ranked = rank_candidates({"clips": clips}, text="雨夜的霓虹下，雨伞从倒影上走过", keywords=["雨夜", "霓虹", "雨伞"], target_duration=2.5)
        self.assertEqual(ranked[0]["clip_id"], "M001")
        self.assertGreaterEqual(ranked[0]["score"], 12)
        self.assertTrue(any("雨夜" in reason for reason in ranked[0]["reasons"]))
        self.assertGreater(ranked[0]["score"], ranked[1]["score"])

    def test_short_segment_reports_shortfall_instead_of_lying(self) -> None:
        clip = make_clip("M001", "short.mp4", tags=["雨夜"], segments=[{"id": "M001-S01", "start": 1.0, "end": 3.0, "description": "雨夜", "tags": ["雨夜"]}])
        candidate = _score_candidate(clip, clip["segments"][0], text="雨夜", keywords=["雨夜"], target_duration=3.0)
        self.assertEqual(candidate["source_in"], 1.0)
        self.assertEqual(candidate["source_out"], 3.0)
        self.assertAlmostEqual(candidate["shortfall"], 1.0)
        self.assertLess(candidate["fit_ratio"], 1.0)
        self.assertIn("短于目标", candidate["note"])

    def test_window_is_centered_when_segment_is_longer_than_target(self) -> None:
        clip = make_clip("M001", "long.mp4", tags=["咖啡"])
        candidate = _score_candidate(clip, {"start": 2.0, "end": 7.0, "tags": ["咖啡"]}, text="咖啡", keywords=["咖啡"], target_duration=2.0)
        self.assertEqual(candidate["source_in"], 3.5)
        self.assertEqual(candidate["source_out"], 5.5)
        self.assertEqual(candidate["shortfall"], 0.0)

    def test_demo_library_all_shots_use_distinct_fitting_clips(self) -> None:
        library = demo_library()
        with local_tempdir() as tmp_name:
            project_dir = make_project(Path(tmp_name), library["clips"])
            script = parse_script(DEMO_SCRIPT.read_text(encoding="utf-8"))
            storyboard = build_storyboard(project_dir, script=script)
            self.assertEqual(len(storyboard["shots"]), 8)
            self.assertEqual(storyboard["summary"]["total_duration"], 21.05)
            self.assertEqual(storyboard["summary"]["weak_count"], 0)
            self.assertEqual(storyboard["summary"]["short_count"], 0)
            self.assertEqual(storyboard["summary"]["unique_clip_count"], 8)
            filenames = {c["id"]: c["filename"] for c in library["clips"]}
            actual = [filenames[s["source_id"]] for s in storyboard["shots"]]
            self.assertEqual(actual, ["city_sunrise.mp4", "morning_coffee.mp4", "rainy_street.mp4", "subway_train.mp4", "mountain_sunrise.mp4", "ocean_waves.mp4", "night_city.mp4", "forest_sunlight.mp4"])
            self.assertEqual(storyboard["summary"]["reused_clip_count"], 0)
            self.assertEqual(storyboard["summary"]["target_duration_sum"], 21.05)
            action_bank = read_json(project_dir / "actions" / "action_bank.json")
            self.assertEqual(action_bank["total_actions"], 24)
            self.assertEqual(action_bank["labeled_action_count"], 24)
            self.assertEqual(len({shot["action_id"] for shot in storyboard["shots"]}), 8)
            for shot in storyboard["shots"]:
                self.assertGreaterEqual(shot["match"]["score"], 12)
                self.assertEqual(shot["flags"], [])
                self.assertAlmostEqual(shot["duration"], shot["target_duration"], places=2)
                self.assertGreaterEqual(shot["source_in"], 0)
                self.assertLessEqual(shot["source_out"], 8.0)
                action = next(item for item in action_bank["actions"] if item["id"] == shot["action_id"])
                self.assertEqual(shot["source_in"], action["cut_in"])
                self.assertEqual(shot["source_out"], action["cut_out"])

    def test_storyboard_carries_many_alternatives_and_deduplicates_shot_texts(self) -> None:
        library = demo_library()
        with local_tempdir() as tmp_name:
            project_dir = make_project(Path(tmp_name), library["clips"])
            script = parse_script(
                "## S01 | 清晨 | 2.5s | 关键词：城市, 晨光\n城市在晨光里醒来。\n"
                "## S01 | 清晨 | 2.5s | 关键词：城市, 晨光\n城市在晨光里醒来。\n"
            )
            storyboard = build_storyboard(project_dir, script=script)
            self.assertEqual(len(storyboard["shots"]), 1)
            alternatives = storyboard["shots"][0]["match"]["alternatives"]
            self.assertGreaterEqual(len(alternatives), 10)
            self.assertEqual(len({s["text"] for s in storyboard["shots"]}), len(storyboard["shots"]))

    def test_build_storyboard_prefers_unused_alternative(self) -> None:
        clips = [
            make_clip("M001", "rain.mp4", tags=["雨夜", "海浪"], segments=[{"id": "M001-S01", "start": 0.0, "end": 4.0, "description": "雨夜 海浪", "tags": ["雨夜", "海浪"]}]),
            make_clip("M002", "ocean.mp4", tags=["雨夜", "海浪"], segments=[{"id": "M002-S01", "start": 0.0, "end": 4.0, "description": "雨夜 海浪", "tags": ["雨夜", "海浪"]}]),
        ]
        script = parse_script("## S01 | 一 | 2s | 关键词：雨夜, 海浪\n雨夜和海浪。\n## S02 | 二 | 2s | 关键词：雨夜, 海浪\n另一个雨夜和海浪。\n")
        with local_tempdir() as tmp_name:
            project_dir = make_project(Path(tmp_name), clips)
            storyboard = build_storyboard(project_dir, script=script)
            sources = [s["source_id"] for s in storyboard["shots"]]
            self.assertEqual(len(set(sources)), 2)
            self.assertEqual(storyboard["summary"]["reused_clip_count"], 0)

    def test_normalize_recomputes_timeline_and_validates_manual_edits(self) -> None:
        clips = [make_clip("M001", "one.mp4", duration=10.0, tags=["咖啡"]), make_clip("M002", "two.mp4", duration=6.0, tags=["城市"])]
        library = {"clips": clips}
        raw = {
            "title": "手动编辑",
            "shots": [
                {"id": "S001", "heading": "A", "text": "咖啡", "target_duration": 3.0, "source_id": "M001", "source_in": 1.0, "source_out": 5.0, "speed": 1.25, "framing": {"mode": "crop", "focus_x": 1.5, "focus_y": -1}, "match": {"score": 80, "reasons": ["x"]}},
                {"id": "S001", "heading": "B", "text": "城市", "target_duration": 4.0, "source_id": "M002", "source_in": 0.0, "source_out": 2.0, "speed": 1.0},
            ],
        }
        normalized = normalize_storyboard(raw, library=library, settings=settings())
        first, second = normalized["shots"]
        self.assertNotEqual(first["id"], second["id"])
        self.assertAlmostEqual(first["duration"], 3.2)
        self.assertAlmostEqual(first["timeline_in"], 0.0)
        self.assertAlmostEqual(first["timeline_out"], 3.2)
        self.assertAlmostEqual(second["timeline_in"], 3.2)
        self.assertAlmostEqual(second["duration"], 2.0)
        self.assertEqual(first["framing"]["focus_x"], 1.0)
        self.assertEqual(first["framing"]["focus_y"], 0.0)
        self.assertIn("short_clip", second["flags"])
        self.assertAlmostEqual(normalized["summary"]["total_duration"], 5.2)
        self.assertEqual(normalized["summary"]["short_count"], 1)

        bad_source = copy.deepcopy(raw)
        bad_source["shots"][0]["source_id"] = "M999"
        with self.assertRaises(PreCutError):
            normalize_storyboard(bad_source, library=library, settings=settings())
        bad_speed = copy.deepcopy(raw)
        bad_speed["shots"][0]["speed"] = 4.0
        with self.assertRaises(PreCutError):
            normalize_storyboard(bad_speed, library=library, settings=settings())
        bad_range = copy.deepcopy(raw)
        bad_range["shots"][0]["source_out"] = 11.0
        with self.assertRaises(PreCutError):
            normalize_storyboard(bad_range, library=library, settings=settings())

    def test_manual_save_is_revisioned_and_conflicts_are_rejected(self) -> None:
        clips = [make_clip("M001", "one.mp4", duration=10.0, tags=["咖啡"])]
        with local_tempdir() as tmp_name:
            project_dir = make_project(Path(tmp_name), clips)
            initial = build_storyboard(project_dir, script=parse_script("咖啡香气。"))
            (project_dir / "storyboard").mkdir(exist_ok=True)
            write_json(project_dir / "storyboard" / "storyboard.json", initial)
            edited = copy.deepcopy(initial)
            edited["shots"][0]["heading"] = "新的标题"
            saved = save_manual_edit(project_dir, {"expected_revision": 1, "storyboard": edited})
            self.assertEqual(saved["revision"], 2)
            self.assertEqual(saved["shots"][0]["heading"], "新的标题")
            history_file = project_dir / "storyboard" / "history" / "storyboard-r0001.json"
            self.assertTrue(history_file.is_file())
            self.assertEqual(read_json(history_file)["shots"][0]["heading"], initial["shots"][0]["heading"])
            with self.assertRaises(PreCutError):
                save_manual_edit(project_dir, {"expected_revision": 1, "storyboard": edited})
            with self.assertRaises(PreCutError):
                save_manual_edit(project_dir, {"expected_revision": 2, "storyboard": {"shots": []}})

    def test_recompute_timeline_flags_reuse_and_weak_match(self) -> None:
        library = {"clips": [make_clip("M001", "one.mp4", duration=10.0, tags=["咖啡"])]}
        board = {
            "shots": [
                {"id": "S001", "source_id": "M001", "source_in": 0, "source_out": 2, "speed": 1, "target_duration": 2, "match": {"score": 50}},
                {"id": "S002", "source_id": "M001", "source_in": 2, "source_out": 4, "speed": 1, "target_duration": 2, "match": {"score": 3}},
            ]
        }
        result = recompute_timeline(board, library, settings())
        self.assertEqual(result["summary"]["reused_clip_count"], 1)
        self.assertEqual(result["summary"]["weak_count"], 1)
        self.assertIn("weak_match", result["shots"][1]["flags"])
        self.assertEqual(result["shots"][0]["timeline_out"], 2.0)
        self.assertEqual(result["shots"][1]["timeline_in"], 2.0)
        self.assertTrue(any("复用" in w for w in result["warnings"]))


if __name__ == "__main__":
    unittest.main()
