from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from precut.media import validate_settings
from precut.render import write_srt
from precut.review import approval_state, preview_dirty, publish_review, record_decision, record_stage1_decision, stage1_approval_state
from precut.util import PreCutError, read_json, sha256_file, write_json, write_text
from tests.helpers import local_tempdir


def make_review_project(tmp: Path) -> Path:
    settings = validate_settings({"width": 1280, "height": 720, "fps": 30, "video_bitrate_kbps": 4000})
    project = {"schema_version": 1, "tool": "PreCut", "version": "1.0.0", "name": "审核测试", "settings": settings}
    write_json(tmp / "project.json", project)
    storyboard = {
        "schema_version": 1,
        "tool": "PreCut",
        "title": "被锁定的版本",
        "revision": 1,
        "settings": settings,
        "shots": [
            {"id": "S001", "order": 1, "heading": "一", "text": "第一镜", "narration": "第一镜", "target_duration": 2.0, "source_id": "M001", "source_in": 0.0, "source_out": 2.0, "speed": 1.0, "duration": 2.0, "timeline_in": 0.0, "timeline_out": 2.0, "framing": {"mode": "crop", "focus_x": 0.5, "focus_y": 0.5}, "audio": True},
        ],
        "summary": {"total_duration": 2.0, "shot_count": 1, "output": {"width": 1280, "height": 720, "fps": 30, "aspect_ratio": "16:9", "video_bitrate_kbps": 4000}},
        "warnings": [],
    }
    write_json(tmp / "storyboard" / "storyboard.json", storyboard)
    review = tmp / "review"
    review.mkdir(parents=True, exist_ok=True)
    write_text(review / "animatic.mp4", "fake preview bytes")
    write_text(review / "poster.jpg", "fake poster bytes")
    record_stage1_decision(tmp, reviewer="阶段1审阅人", note="图片分镜已核对")
    publish_review(tmp, {"width": 640, "height": 360, "fps": 30})
    return tmp


class ReviewGateTests(unittest.TestCase):
    def test_pending_until_explicit_review_then_approved_binds_hashes(self) -> None:
        with local_tempdir() as name:
            project = make_review_project(Path(name))
            self.assertEqual(approval_state(project)["status"], "pending")
            self.assertFalse(approval_state(project)["effective"])
            state = record_decision(project, decision="approved", reviewer="测试审阅人", note="已核对")
            self.assertEqual(state["status"], "approved")
            self.assertTrue(state["effective"])
            record = read_json(project / "approval.json")
            manifest = read_json(project / "review" / "review_manifest.json")
            self.assertEqual(record["storyboard_sha256"], manifest["storyboard_sha256"])
            self.assertEqual(record["preview_sha256"], manifest["preview_sha256"])
            self.assertEqual(record["stage1_sha256"], manifest["stage1_sha256"])
            self.assertEqual(record["reviewer"], "测试审阅人")
            self.assertEqual(record["manifest_sha256"], sha256_file(project / "review" / "review_manifest.json"))

    def test_blank_reviewer_is_rejected_and_writes_no_receipt(self) -> None:
        with local_tempdir() as name:
            project = make_review_project(Path(name))
            with self.assertRaises(PreCutError):
                record_decision(project, decision="approved", reviewer="   ")
            self.assertFalse((project / "approval.json").exists())
            self.assertEqual(approval_state(project)["status"], "pending")

    def test_editing_storyboard_invalidates_approval_and_blocks_new_decision(self) -> None:
        with local_tempdir() as name:
            project = make_review_project(Path(name))
            record_decision(project, decision="approved", reviewer="审阅人")
            sb_path = project / "storyboard" / "storyboard.json"
            data = read_json(sb_path)
            data["shots"][0]["heading"] = "被手动改过"
            data["revision"] = 2
            write_json(sb_path, data)
            state = approval_state(project)
            self.assertEqual(state["status"], "stale")
            self.assertFalse(state["effective"])
            self.assertTrue(preview_dirty(project)[0])
            with self.assertRaises(PreCutError):
                record_decision(project, decision="approved", reviewer="审阅人")

    def test_preview_tampering_invalidates_approval(self) -> None:
        with local_tempdir() as name:
            project = make_review_project(Path(name))
            record_decision(project, decision="approved", reviewer="审阅人")
            write_text(project / "review" / "animatic.mp4", "different bytes")
            state = approval_state(project)
            self.assertEqual(state["status"], "stale")
            self.assertFalse(state["effective"])
            with self.assertRaises(PreCutError):
                record_decision(project, decision="approved", reviewer="审阅人")

    def test_reject_is_effective_but_never_approved(self) -> None:
        with local_tempdir() as name:
            project = make_review_project(Path(name))
            state = record_decision(project, decision="rejected", reviewer="审阅人", note="第三镜太快")
            self.assertEqual(state["status"], "rejected")
            self.assertTrue(state["effective"])
            self.assertNotEqual(state["record"]["decision"], "approved")
            # Rejection does not let export-final through; caller checks status=approved.
            self.assertTrue(state["effective"] and state["status"] != "approved")

    def test_no_preview_means_cannot_approve(self) -> None:
        with local_tempdir() as name:
            project = Path(name)
            write_json(project / "project.json", {"schema_version": 1, "tool": "PreCut", "name": "x", "settings": validate_settings({})})
            write_json(project / "storyboard" / "storyboard.json", {"shots": [], "summary": {"total_duration": 0}})
            self.assertEqual(approval_state(project)["status"], "preview_missing")
            self.assertTrue(preview_dirty(project)[0])
            with self.assertRaises(PreCutError):
                record_decision(project, decision="approved", reviewer="审阅人")
            self.assertFalse((project / "approval.json").exists())

    def test_stage1_gate_blocks_video_until_explicit_image_board_confirmation(self) -> None:
        with local_tempdir() as name:
            project = Path(name)
            settings = validate_settings({"width": 1280, "height": 720, "fps": 30, "video_bitrate_kbps": 4000})
            write_json(project / "project.json", {"schema_version": 1, "tool": "PreCut", "name": "阶段门禁", "settings": settings})
            write_json(
                project / "storyboard" / "storyboard.json",
                {"shots": [{"id": "S001", "source_id": "M001", "source_in": 0, "source_out": 2, "speed": 1, "target_duration": 2}], "summary": {"total_duration": 2.0, "shot_count": 1}},
            )
            review = project / "review"
            review.mkdir(parents=True, exist_ok=True)
            write_text(review / "animatic.mp4", "a legacy or stray preview")
            write_text(review / "poster.jpg", "poster")
            self.assertEqual(stage1_approval_state(project)["status"], "pending")
            # No video manifest can be published before stage 1 is confirmed.
            with self.assertRaises(PreCutError):
                publish_review(project, {"width": 640, "height": 360, "fps": 30})
            # Blank confirmation never opens the gate and writes nothing.
            with self.assertRaises(PreCutError):
                record_stage1_decision(project, reviewer="  ")
            self.assertFalse((project / "stage1_approval.json").exists())
            # Final approval is also impossible before stage 1.
            with self.assertRaises(PreCutError):
                record_decision(project, decision="approved", reviewer="最终审阅人")
            approved = record_stage1_decision(project, reviewer="阶段1审阅人", note="只确认图片分镜")
            self.assertEqual(approved["status"], "approved")
            self.assertTrue(approved["effective"])
            receipt = read_json(project / "stage1_approval.json")
            self.assertEqual(receipt["stage"], "image_storyboard")
            self.assertEqual(receipt["output_kind"], "images_only")
            self.assertEqual(receipt["storyboard_sha256"], sha256_file(project / "storyboard" / "storyboard.json"))
            manifest = publish_review(project, {"width": 640, "height": 360, "fps": 30})
            self.assertEqual(manifest["stage1_sha256"], approved["receipt_sha256"])
            sb_path = project / "storyboard" / "storyboard.json"
            storyboard = read_json(sb_path)
            storyboard["shots"][0]["heading"] = "改了图片分镜"
            storyboard["revision"] = 2
            write_json(sb_path, storyboard)
            self.assertEqual(stage1_approval_state(project)["status"], "stale")
            self.assertTrue(preview_dirty(project)[0])
            with self.assertRaises(PreCutError):
                record_decision(project, decision="approved", reviewer="最终审阅人")

    def test_srt_timecodes_are_contiguous(self) -> None:
        board = {"shots": [
            {"id": "S001", "narration": "早", "text": "早", "timeline_in": 0.0, "timeline_out": 2.5},
            {"id": "S002", "narration": "雨", "text": "雨", "timeline_in": 2.5, "timeline_out": 5.0},
        ]}
        with local_tempdir() as name:
            path = write_srt(board, Path(name) / "out.srt")
            text = path.read_text(encoding="utf-8")
            self.assertIn("00:00:00,000 --> 00:00:02,500", text)
            self.assertIn("00:00:02,500 --> 00:00:05,000", text)
            self.assertIn("\n2\n", text)


if __name__ == "__main__":
    unittest.main()
