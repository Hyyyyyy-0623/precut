from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path
from unittest.mock import patch

from precut.docgen import write_storyboard_documents
from precut.media import validate_settings
from precut.util import read_json, write_json, write_text
from precut.web import _start_final_job
from tests.helpers import local_tempdir


def make_min_project(tmp: Path) -> Path:
    settings = validate_settings({"width": 1280, "height": 720, "fps": 30, "video_bitrate_kbps": 4000})
    write_json(tmp / "project.json", {"schema_version": 1, "tool": "PreCut", "version": "1.0.0", "name": "文档测试", "settings": settings})
    write_json(tmp / "review" / "review_manifest.json", {"storyboard_sha256": "x", "preview_sha256": "y"})
    write_text(tmp / "review" / "animatic.mp4", "preview")
    board = {
        "schema_version": 1,
        "tool": "PreCut",
        "title": "文档标题",
        "revision": 2,
        "settings": settings,
        "shots": [
            {
                "id": "S001", "order": 1, "heading": "第一镜", "text": "文字 <脚本> & 引号", "narration": "第一镜旁白",
                "target_duration": 2.0, "source_id": "M001", "source_title": "素材一", "source_filename": "one.mp4",
                "source_in": 0.0, "source_out": 2.0, "speed": 1.0, "duration": 2.0, "timeline_in": 0.0, "timeline_out": 2.0,
                "framing": {"mode": "crop", "focus_x": 0.5, "focus_y": 0.5}, "audio": True,
                "match": {"score": 77, "reasons": ["标签命中「咖啡」"], "alternatives": []}, "flags": [],
            }
        ],
        "summary": {
            "shot_count": 1, "total_duration": 2.0, "target_duration_sum": 2.0, "weak_count": 0, "short_count": 0,
            "unique_clip_count": 1, "reused_clip_count": 0, "clip_usage": {"M001": ["S001"]},
            "output": {"width": 1280, "height": 720, "fps": 30, "aspect_ratio": "16:9", "video_bitrate_kbps": 4000},
        },
        "warnings": ["提示 <b>仅测试</b>"],
    }
    write_json(tmp / "storyboard" / "storyboard.json", board)
    write_json(tmp / "library.json", {"clips": [{"id": "M001", "title": "素材一", "filename": "one.mp4", "duration": 2.0}]})
    return tmp


class WebTests(unittest.TestCase):
    def test_final_job_status_is_serialisable_and_never_contains_thread_handle(self) -> None:
        with local_tempdir() as name:
            project = Path(name)
            with patch("precut.web.approval_state", return_value={"status": "approved", "effective": True, "record": {}}), patch(
                "precut.web.render_final",
                return_value={"file": "final/mock.mp4", "ok": True, "sha256": "abc123", "duration": 2.5},
            ):
                started = _start_final_job(project, {"storyboard_revision": 3})
                thread = started["_thread"]
                thread.join(timeout=5)
                self.assertFalse(thread.is_alive())
            raw = (project / "final" / "job_status.json").read_text(encoding="utf-8")
            data = json.loads(raw)
            self.assertEqual(data["status"], "done")
            self.assertEqual(data["revision"], 3)
            self.assertEqual(data["verification_ok"], True)
            self.assertNotIn("_thread", data)
            self.assertNotIn("Thread", raw)

    def test_documents_escape_text_and_embed_metadata(self) -> None:
        with local_tempdir() as name:
            project = make_min_project(Path(name))
            paths = write_storyboard_documents(project)
            for key in ("html", "md", "csv", "srt"):
                self.assertTrue(Path(paths[key]).is_file(), key)
            html = Path(paths["html"]).read_text(encoding="utf-8")
            self.assertIn("文档标题", html)
            self.assertIn("1280×720", html)
            self.assertNotIn("1280.0×720.0", html)
            self.assertIn("文字 &lt;脚本&gt; &amp; 引号", html)
            self.assertIn("提示 &lt;b&gt;仅测试&lt;/b&gt;", html)
            self.assertNotIn("<script>alert", html)
            md = Path(paths["md"]).read_text(encoding="utf-8")
            self.assertIn("第一镜", md)
            csv = Path(paths["csv"]).read_text(encoding="utf-8-sig")
            self.assertIn("文字 <脚本> & 引号", csv)
            srt = Path(paths["srt"]).read_text(encoding="utf-8")
            self.assertIn("第一镜旁白", srt)
            self.assertIn("00:00:00,000 --> 00:00:02,000", srt)

    def test_rematch_api_returns_expanded_candidate_pool(self) -> None:
        from precut.actions import (
            DEFAULT_ANALYSIS_FPS,
            DEFAULT_MAX_ACTION,
            DEFAULT_MIN_ACTION,
            DEFAULT_MIN_VISUAL_DIFF,
            _action_bank_signature,
        )
        from precut.web import build_ui_server

        with local_tempdir() as name:
            project = make_min_project(Path(name))
            library = read_json(project / "library.json")
            actions = []
            for i in range(12):
                aid = f"A{i + 1:04d}"
                actions.append({
                    "id": aid, "source_id": "M001", "clip_title": "素材一", "filename": "one.mp4",
                    "index_in_clip": i + 1, "cut_in": i * 2.0, "cut_out": i * 2.0 + 2.0,
                    "start": i * 2.0, "end": i * 2.0 + 2.0, "duration": 2.0, "keyframe_time": i * 2.0 + 1.0,
                    "still": f"actions/{aid}/still.jpg", "description": "海浪拍打沙滩",
                    "annotation_tags": ["海浪"], "auto_tags": [], "tags": ["海浪"],
                    "label_status": "annotated", "cut_source": "annotated_boundaries",
                    "visual": {"brightness": 0.5, "warmth": 0.0, "saturation": 0.4, "dominant_colors": []},
                    "motion": {"mean": 0.01, "peak": 0.02, "level": "中等运动", "relative": 0.5},
                    "clip_tags": [], "clip_description": "",
                })
            write_json(project / "actions" / "action_bank.json", {
                "schema_version": 1, "tool": "PreCut", "generated_at": "2026-01-01T00:00:00+00:00",
                "input_signature": _action_bank_signature(library),
                "settings": {
                    "min_action": DEFAULT_MIN_ACTION, "max_action": DEFAULT_MAX_ACTION,
                    "analysis_fps": DEFAULT_ANALYSIS_FPS, "min_visual_diff": DEFAULT_MIN_VISUAL_DIFF,
                },
                "total_actions": len(actions), "labeled_action_count": len(actions),
                "clips": [], "actions": actions, "warnings": [],
            })
            server = build_ui_server(project, port=0)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                port = server.server_address[1]
                request = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/rematch",
                    data=json.dumps({"text": "海浪", "keywords": ["海浪"], "target_duration": 2.0, "limit": 30}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(request, timeout=5) as response:
                    data = json.loads(response.read().decode("utf-8"))
                self.assertEqual(data["total"], 12)
                self.assertEqual(len(data["candidates"]), 12)
                self.assertTrue(all(c.get("action_id") for c in data["candidates"]))
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
