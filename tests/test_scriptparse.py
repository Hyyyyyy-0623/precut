from __future__ import annotations

import unittest

from precut.scriptparse import estimate_duration, extract_keywords, parse_script, query_tokens
from precut.util import PreCutError


class ScriptParseTests(unittest.TestCase):
    def test_structured_shot_headings_parse_metadata(self) -> None:
        script = parse_script(
            "# 把一天交给光\n\n"
            "## S01 | 清晨的城市 | 3.0s | 关键词：城市, 日出, 天际线\n"
            "城市在晨光里醒来，太阳从楼群后升起。\n\n"
            "## S02 | 窗边咖啡 | 2.5s | 关键词：咖啡、蒸汽\n"
            "咖啡冒着热气，窗边的笔记本被照亮。\n",
        )
        self.assertEqual(script["title"], "把一天交给光")
        self.assertEqual(len(script["shots"]), 2)
        first, second = script["shots"]
        self.assertEqual(first["id"], "S001")
        self.assertEqual(first["heading"], "清晨的城市")
        self.assertEqual(first["target_duration"], 3.0)
        self.assertEqual(first["duration_source"], "explicit_heading")
        self.assertEqual(first["keywords"], ["城市", "日出", "天际线"])
        self.assertEqual(first["text"], "城市在晨光里醒来，太阳从楼群后升起。")
        self.assertEqual(second["target_duration"], 2.5)
        self.assertEqual(second["keywords"], ["咖啡", "蒸汽"])
        self.assertNotIn("关键词", second["text"])

    def test_plain_narration_lines_become_separate_beats(self) -> None:
        script = parse_script("清晨的城市醒来。\n咖啡冒着热气。\n海浪拍打沙滩。\n")
        self.assertEqual(len(script["shots"]), 3)
        self.assertEqual([s["id"] for s in script["shots"]], ["S001", "S002", "S003"])
        for shot in script["shots"]:
            self.assertEqual(shot["duration_source"], "estimated")
            self.assertGreaterEqual(shot["target_duration"], 2.0)
            self.assertLessEqual(shot["target_duration"], 8.0)
            self.assertTrue(shot["keywords"])

    def test_paragraph_sentence_split_and_inline_duration_keywords(self) -> None:
        script = parse_script(
            "第一句，城市醒来。[3.5s] 关键词：城市、晨光\n\n"
            "咖啡冒着热气。笔记本摊开在窗边！这是同一段的第二句。",
            title="测试片",
            split_mode="auto",
        )
        self.assertEqual(script["title"], "测试片")
        self.assertEqual(len(script["shots"]), 4)
        self.assertEqual(script["shots"][0]["target_duration"], 3.5)
        self.assertIn("城市", script["shots"][0]["keywords"])
        self.assertNotIn("关键词", script["shots"][0]["text"])
        self.assertNotIn("[3.5s]", script["shots"][0]["text"])
        # A multi-line paragraph stays one beat; split_mode=sentence splits it.
        sentence_script = parse_script(
            "咖啡冒着热气。笔记本摊开在窗边！这是同一段的第三句。",
            split_mode="sentence",
        )
        self.assertEqual(len(sentence_script["shots"]), 3)

    def test_timestamp_prefix_and_metadata_duration_line(self) -> None:
        script = parse_script(
            "## S01 | 街角\n00:00–00:03 雨落在霓虹灯下的街道。\n\n"
            "## S02 | 海浪\n时长：2.5s\n白色的浪涌上沙滩。\n"
        )
        self.assertEqual(script["shots"][0]["target_duration"], 3.0)
        self.assertEqual(script["shots"][0]["duration_source"], "explicit_timestamp")
        self.assertNotIn("00:00", script["shots"][0]["text"])
        self.assertEqual(script["shots"][1]["target_duration"], 2.5)
        self.assertNotIn("时长", script["shots"][1]["text"])

    def test_default_duration_and_estimate(self) -> None:
        script = parse_script("第一句。\n第二句。", default_duration=4.2)
        self.assertEqual([s["target_duration"] for s in script["shots"]], [4.2, 4.2])
        self.assertEqual(script["shots"][0]["duration_source"], "default")
        self.assertGreater(estimate_duration("很长" * 100), estimate_duration("短"))
        self.assertLessEqual(estimate_duration("很长" * 100), 8.0)

    def test_headings_without_pipes_and_prose_before_first_shot_are_tolerated(self) -> None:
        script = parse_script("# 标题\n\n说明文字。\n\n## 开头\n一个小镜头。\n\n## 结尾\n另一个镜头。\n")
        self.assertEqual(len(script["shots"]), 2)
        self.assertTrue(any("说明文字" in warning for warning in script["warnings"]))
        self.assertEqual(script["shots"][0]["heading"], "开头")

    def test_shot_numbers_never_duplicate_content(self) -> None:
        script = parse_script(
            "# 分镜脚本\n"
            "## S01 | 清晨的城市 | 2.5s | 关键词：城市, 晨光\n"
            "城市在晨光里醒来。\n\n"
            "## S02 | 窗边咖啡\n"
            "S02 咖啡冒着热气，窗边的笔记本被照亮。\n\n"
            "## 镜头3：海浪拍打沙滩，白色泡沫涌上来。\n\n"
            "## S01 | 清晨的城市 | 2.5s\n"
            "城市在晨光里醒来。\n\n"
            "## S04 | 重复正文\n"
            "咖啡冒着热气，窗边的笔记本被照亮。\n"
        )
        shots = script["shots"]
        self.assertEqual([s["id"] for s in shots], ["S001", "S002", "S003"])
        self.assertEqual([s["shot_number"] for s in shots], [1, 2, 3])
        bodies = [s["text"] for s in shots]
        self.assertEqual(len(set(bodies)), len(bodies))
        self.assertNotIn("S02", bodies[1])
        self.assertIn("海浪拍打沙滩", bodies[2])
        self.assertTrue(any("重复" in w for w in script["warnings"]))

    def test_auto_mode_extracts_more_beats_from_multiline_paragraphs(self) -> None:
        script = parse_script("城市在晨光里醒来。咖啡冒着热气。\n海浪拍打沙滩。\n\n列车驶过小镇。\n")
        self.assertEqual(len(script["shots"]), 4)
        self.assertEqual(
            [s["text"] for s in script["shots"]],
            ["城市在晨光里醒来。", "咖啡冒着热气。", "海浪拍打沙滩。", "列车驶过小镇。"],
        )

    def test_empty_script_raises(self) -> None:
        with self.assertRaises(PreCutError):
            parse_script("   \n\n  ")

    def test_keywords_and_tokens_are_normalized(self) -> None:
        keywords = extract_keywords("雨夜街角，霓虹倒影。", None)
        self.assertIn("雨夜", keywords)
        self.assertIn("霓虹", keywords)
        tokens = query_tokens("清晨 City Sunrise 咖啡")
        self.assertIn("清晨", tokens)
        self.assertIn("city", tokens)
        self.assertIn("sunrise", tokens)
        self.assertIn("咖啡", tokens)


if __name__ == "__main__":
    unittest.main()

