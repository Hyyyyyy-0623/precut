"""Small, reproducible benchmark for PreCut's action-level match.

Usage:
    python examples/evaluate_matching.py --project "path/to/project"

Compares, on the project's current script and annotations:
  * legacy segment-window rank_candidates (v1.1 behaviour): was the clip right?
    did its chosen source window exactly cover the intended action unit?
  * v1.2 rank_actions: did the top action match the storyboard's action_id and
    exactly preserve that action's cut_in/cut_out?

This is an evaluation helper only; it never renders video or writes the project.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from precut.actions import load_action_bank
from precut.matching import rank_actions, rank_candidates
from precut.media import load_library
from precut.scriptparse import load_script
from precut.util import read_json


def _iou(a0: float, a1: float, b0: float, b1: float) -> float:
    inter = max(0.0, min(a1, b1) - max(a0, b0))
    union = max(a1, b1) - min(a0, b0)
    return inter / union if union > 0 else 0.0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--project", required=True, help="带动作库、脚本、当前 storyboard 的项目目录")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    project = Path(args.project).resolve()
    library = load_library(project)
    script = load_script(project)
    bank = load_action_bank(project)
    if not bank:
        raise SystemExit("项目没有 actions/action_bank.json，请先运行 precut actions。")
    storyboard = read_json(project / "storyboard" / "storyboard.json")
    by_action = {a["id"]: a for a in bank["actions"]}
    rows = []
    correct_action = 0
    old_clip = 0
    old_exact = 0
    new_exact = 0
    ious: list[float] = []
    margins: list[float] = []
    for shot, spec in zip(storyboard.get("shots", []), script.get("shots", [])):
        expected = by_action.get(shot.get("action_id"))
        if not expected:
            continue
        ranked = rank_actions(
            bank, library, text=spec.get("text", ""), keywords=spec.get("keywords", []),
            target_duration=float(spec.get("target_duration") or 3.0), limit=50,
        )
        top = ranked[0]
        second = ranked[1] if len(ranked) > 1 else None
        margin = round(float(top["rank_score"]) - float(second["rank_score"]), 2) if second else None
        old = rank_candidates(
            library, text=spec.get("text", ""), keywords=spec.get("keywords", []),
            target_duration=float(spec.get("target_duration") or 3.0), limit=50,
        )[0]
        iou = _iou(float(old["source_in"]), float(old["source_out"]), float(expected["cut_in"]), float(expected["cut_out"]))
        correct_clip = old["clip_id"] == expected["source_id"]
        exact_old = iou >= 0.999
        exact_new = (
            top["action_id"] == expected["id"]
            and abs(float(shot["source_in"]) - float(expected["cut_in"])) <= 0.005
            and abs(float(shot["source_out"]) - float(expected["cut_out"])) <= 0.005
        )
        correct_action += top["action_id"] == expected["id"]
        old_clip += correct_clip
        old_exact += exact_old
        new_exact += exact_new
        ious.append(iou)
        if margin is not None:
            margins.append(margin)
        rows.append(
            {
                "shot": shot.get("id"), "expected_action": expected["id"],
                "old_clip": old["clip_id"], "old_window": [old["source_in"], old["source_out"]],
                "old_clip_correct": correct_clip, "old_window_iou": round(iou, 3), "old_exact_cut": exact_old,
                "new_action": top["action_id"], "new_score": top["score"], "new_rank_score": top["rank_score"],
                "new_margin_over_second": margin, "new_action_correct": top["action_id"] == expected["id"],
                "new_exact_cut": exact_new,
            }
        )
    summary = {
        "shots": len(rows),
        "old_clip_correct": old_clip,
        "old_exact_action_window": old_exact,
        "old_mean_window_iou": round(sum(ious) / len(ious), 3) if ious else 0.0,
        "new_action_top1": correct_action,
        "new_exact_action_cut": new_exact,
        "new_mean_margin_over_second": round(sum(margins) / len(margins), 2) if margins else None,
        "new_min_margin_over_second": min(margins) if margins else None,
    }
    if args.json:
        print(json.dumps({"summary": summary, "rows": rows}, ensure_ascii=False, indent=2))
    else:
        for row in rows:
            print(
                f"{row['shot']}  目标 {row['expected_action']}  "
                f"旧: {row['old_clip']} [{row['old_window'][0]:.2f}–{row['old_window'][1]:.2f}] IoU {row['old_window_iou']:.2f}  "
                f"新: {row['new_action']} score {row['new_score']:g} margin {row['new_margin_over_second']}  "
                f"{'✓ 精确切点' if row['new_exact_cut'] else '× 不一致'}"
            )
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

