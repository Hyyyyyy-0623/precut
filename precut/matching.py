from __future__ import annotations

import copy
import re
import shutil
from pathlib import Path
from typing import Any

from .media import validate_settings
from .actions import ensure_action_bank
from .scriptparse import _dedupe_shots, extract_keywords, load_script, query_tokens
from .util import (
    PreCutError,
    clamp,
    ensure_project,
    finite_number,
    load_library,
    now_iso,
    read_json,
    write_json,
)


WEAK_SCORE_THRESHOLD = 12.0
MATCH_ALTERNATIVE_LIMIT = 24

# Query-side visual vocabulary.  The set is deliberately small, transparent
# and bilingual: it bridges common Chinese script wording to the semantic tags
# we write on action keyframes (which may be English) and to the physical
# attributes measured on those keyframes (brightness, warmth, motion, colour).
QUERY_GROUPS: list[dict[str, Any]] = [
    {"name": "城市", "triggers": ["城市", "都市", "city", "urban", "天际线", "skyline", "高楼", "楼群", "建筑", "街道", "街角", "street", "downtown"], "expand": ["city", "urban", "skyline", "building", "street", "downtown", "楼群", "高楼", "建筑", "街角", "街道"]},
    {"name": "清晨", "triggers": ["清晨", "早晨", "晨光", "晨曦", "黎明", "破晓", "日出", "朝阳", "sunrise", "dawn", "morning"], "expand": ["sunrise", "dawn", "morning", "sunlight", "晨光", "清晨", "日出"]},
    {"name": "夜晚/星空", "triggers": ["夜晚", "夜色", "夜景", "夜城", "深夜", "星空", "星星", "流星", "满月", "月亮", "night", "starry", "moon", "stars", "meteor", "nightscape"], "expand": ["night", "nightscape", "starry", "stars", "moon", "meteor", "夜晚", "夜色", "星空", "月亮", "流星"]},
    {"name": "雨", "triggers": ["雨夜", "下雨", "雨天", "雨伞", "雨滴", "雨点", "rain", "rainy", "umbrella", "raindrop"], "expand": ["rain", "rainy", "wet", "umbrella", "reflection", "雨", "雨夜", "雨伞", "雨滴", "倒影"]},
    {"name": "霓虹", "triggers": ["霓虹", "neon", "霓虹灯", "招牌", "彩灯", "倒影", "reflection"], "expand": ["neon", "sign", "reflection", "lights", "霓虹", "招牌", "倒影", "灯光"]},
    {"name": "咖啡/室内", "triggers": ["咖啡", "coffee", "cafe", "espresso", "蒸汽", "书桌", "笔记", "窗边", "室内", "desk", "notebook", "cup"], "expand": ["coffee", "cafe", "cup", "steam", "desk", "notebook", "window", "咖啡", "咖啡杯", "蒸汽", "书桌", "笔记本", "窗边"]},
    {"name": "森林", "triggers": ["森林", "树林", "林间", "树冠", "树干", "forest", "woods", "canopy"], "expand": ["forest", "woods", "tree", "trees", "canopy", "leaves", "sunbeam", "森林", "树林", "树冠", "树干", "树叶", "光柱"]},
    {"name": "山", "triggers": ["山巅", "山脉", "群山", "山间", "雪山", "云海", "mountain", "mountains", "alpine", "ridge", "peak"], "expand": ["mountain", "mountains", "ridge", "peak", "snow", "mist", "cloud", "山", "群山", "山脉", "山巅", "云海", "雪", "雾"]},
    {"name": "海", "triggers": ["海边", "大海", "海洋", "海浪", "海面", "沙滩", "海岸", "浪花", "ocean", "sea", "beach", "waves", "shore"], "expand": ["ocean", "sea", "beach", "waves", "shore", "foam", "seagull", "海", "海洋", "海浪", "沙滩", "海岸", "浪花", "海鸥"]},
    {"name": "列车", "triggers": ["列车", "火车", "地铁", "train", "subway", "railway", "车窗", "窗外"], "expand": ["train", "subway", "railway", "window", "fields", "countryside", "town", "列车", "火车", "车窗", "田野", "小镇"]},
    {"name": "光/温暖", "triggers": ["晨光", "阳光", "光柱", "金色", "暖色", "温暖", "sunlight", "golden", "warm", "sunbeam"], "expand": ["sunlight", "golden", "warm", "glow", "sunbeam", "light", "晨光", "阳光", "光柱", "金色", "暖色", "光晕"]},
    {"name": "云/天气", "triggers": ["薄云", "云海", "云朵", "云雾", "cloud", "clouds", "mist", "fog"], "expand": ["cloud", "clouds", "mist", "fog", "云", "薄云", "云海", "云雾"]},
    {"name": "动作", "triggers": ["奔跑", "跑步", "跳", "跃", "冲", "飞驰", "追", "打斗", "挥", "舞", "旋转", "升空", "run", "jump", "chase", "dance", "fly"], "expand": ["run", "jump", "chase", "dance", "fly", "奔跑", "跳跃", "飞驰", "追逐", "打斗", "旋转", "升空"]},
]

_QUERY_COLORS = {
    "红色": ["红色", "红"], "橙色": ["橙色", "橙"], "黄色": ["黄色", "黄"], "金色": ["金色", "金"],
    "绿色": ["绿色", "绿"], "青色": ["青色", "青"], "蓝色": ["蓝色", "蓝"], "紫色": ["紫色", "紫"],
    "粉色": ["粉色", "粉"], "白色": ["白色", "白"], "黑色": ["黑色", "黑"], "灰色": ["灰色", "灰"],
}


def _lc(value: Any) -> str:
    return str(value or "").strip().lower()


def _active_query_groups(query: str) -> list[dict[str, Any]]:
    low = _lc(query)
    active: list[dict[str, Any]] = []
    for group in QUERY_GROUPS:
        if any(trigger.lower() in low for trigger in group["triggers"]):
            active.append(group)
    return active


def _visual_match_bonus(action: dict[str, Any], query: str) -> tuple[float, list[str]]:
    """Score explicitly inferred visual cues against measured action attributes."""
    low = _lc(query)
    visual = action.get("visual") or {}
    motion = action.get("motion") or {}
    brightness = float(visual.get("brightness") or 0.0)
    warmth = float(visual.get("warmth") or 0.0)
    saturation = float(visual.get("saturation") or 0.0)
    colors = list(visual.get("dominant_colors") or [])
    bonus = 0.0
    notes: list[str] = []
    night = any(token in low for token in ("夜色", "夜景", "夜城", "夜晚", "星空", "星夜", "月亮", "流星", "night", "moon", "starry"))
    bright = any(token in low for token in ("清晨", "早晨", "晨光", "阳光", "白天", "正午", "明亮", "sunlight", "morning", "bright"))
    if night:
        if brightness <= 0.34:
            bonus += 3.0
            notes.append("偏暗")
    elif bright and brightness >= 0.5:
        bonus += 3.0
        notes.append("明亮")
    warm = any(token in low for token in ("温暖", "暖色", "金色", "晨光", "朝阳", "黄昏", "日落", "蜜桃", "golden", "warm", "sunset"))
    cool = any(token in low for token in ("冷色", "蓝紫", "蓝调", "夜色", "雨夜", "海洋", "海面", "cool", "blue"))
    if warm and warmth >= 0.045:
        bonus += 2.0
        notes.append("暖色")
    if cool and warmth <= -0.06:
        bonus += 2.0
        notes.append("冷色")
    if any(token in low for token in ("高饱和", "鲜艳", "浓郁", "霓虹", "绚丽")) and saturation >= 0.45:
        bonus += 1.5
        notes.append("色彩饱和")
    wanted_colors = [name for name, aliases in _QUERY_COLORS.items() if any(alias in low for alias in aliases)]
    for color in wanted_colors:
        if color in colors:
            bonus += 2.5
            notes.append(f"{color}主色")
            break
    high_action = any(token in low for token in ("奔跑", "跑步", "跳跃", "跃起", "起跳", "追逐", "奔跑", "飞驰", "打斗", "旋转", "舞蹈", "升空", "run", "jump", "chase", "dance", "fly"))
    low_action = any(token in low for token in ("静止", "安静", "静坐", "站立", "等待", "停留", "凝视", "still", "quiet", "sit", "wait", "stay"))
    mean_motion = float(motion.get("mean") or 0.0)
    relative = float(motion.get("relative") or 0.5)
    if high_action and (mean_motion >= 0.009 or relative >= 0.6):
        bonus += 3.0
        notes.append("动作明显")
    if low_action and (mean_motion <= 0.005 or relative <= 0.3):
        bonus += 2.0
        notes.append("动作安静")
    return min(12.0, round(bonus, 1)), notes


def _score_action(
    action: dict[str, Any],
    clip: dict[str, Any],
    *,
    text: str,
    keywords: list[str],
    target_duration: float,
    active_groups: list[dict[str, Any]],
) -> dict[str, Any]:
    kws = _duplicates([_lc(k) for k in keywords if _lc(k)])
    query_low = _lc(text) + " " + " ".join(kws)
    sem_tags = _lower_list(action.get("annotation_tags") or [])
    auto_tags = _lower_list(action.get("auto_tags") or [])
    clip_tags = _lower_list(clip.get("tags") or [])
    tags = _lower_list(action.get("tags") or sem_tags + auto_tags + clip_tags)
    desc = _lc(action.get("description"))
    clip_desc = _lc(clip.get("description"))
    title = f"{_lc(clip.get('title'))} {_lc(clip.get('filename'))} {_lc(action.get('clip_title'))}".strip()
    fields = [
        ("动作标签", " | ".join(sem_tags), set(query_tokens(" ".join(sem_tags))), 1.0),
        ("画面标签", " | ".join(auto_tags), set(query_tokens(" ".join(auto_tags))), 0.86),
        ("素材标签", " | ".join(clip_tags), set(query_tokens(" ".join(clip_tags))), 0.80),
        ("动作描述", desc, set(query_tokens(desc)), 0.90),
        ("素材描述", clip_desc, set(query_tokens(clip_desc)), 0.55),
        ("标题", title, set(query_tokens(title)), 0.64),
    ]
    union_blob = " | ".join(blob for _, blob, _, _ in fields if blob)
    union_tokens: set[str] = set()
    for _, _, toks, _ in fields:
        union_tokens |= toks

    keyword_weight_sum = 0.0
    reasons: list[str] = []
    keyword_seen: set[str] = set()
    for k in kws:
        hit_weight = 0.0
        hit_label = ""
        hit_field = ""
        for label, blob, toks, weight in fields:
            if not blob and not toks:
                continue
            if k in blob or k in toks:
                if weight > hit_weight:
                    hit_weight, hit_label, hit_field = weight, label, blob
        if hit_weight == 0.0:
            # a multi-word Chinese keyword can still be covered by all its bigrams
            ktoks = [t for t in query_tokens(k) if t]
            if len(ktoks) >= 2 and all((t in union_tokens) or (t in union_blob) for t in ktoks):
                hit_weight, hit_label = 0.62, "词段"
        if hit_weight == 0.0:
            for group in active_groups:
                keywords_group = set(t.lower() for t in group["triggers"] + group["expand"])
                if k in keywords_group:
                    if any(term.lower() in union_blob or term.lower() in union_tokens for term in group["expand"]):
                        hit_weight, hit_label = 0.40, "语义扩展"
                        if k not in keyword_seen and len(reasons) < 3:
                            reasons.append(f"语义关联「{k}」≈{' / '.join(group['expand'][:3])}")
                        break
        keyword_weight_sum += hit_weight
        if hit_weight > 0 and k not in keyword_seen:
            keyword_seen.add(k)
            if len(reasons) < 3 and hit_label != "语义扩展":
                reasons.append(f"{hit_label}命中「{k}」")

    kw_score = 55.0 * (keyword_weight_sum / len(kws)) if kws else 0.0
    q_tokens = _duplicates(query_tokens(query_low))[:80]
    token_cov_sum = 0.0
    for token in q_tokens:
        best = 0.0
        for label, blob, toks, weight in fields:
            if (token in blob) or (token in toks):
                best = max(best, weight if weight <= 0.9 else 0.92)
        token_cov_sum += best
    token_coverage = token_cov_sum / len(q_tokens) if q_tokens else 0.0
    token_score = 20.0 * token_coverage
    desc_bonus = 0.0
    if desc and kws:
        desc_bonus = 5.0 * sum(1 for k in kws if k in desc) / len(kws)
    # Theme groups contribute a small coherence bonus (they reward a matching
    # scene concept, not just an isolated word collision).
    group_hits: list[str] = []
    for group in active_groups:
        if any(term.lower() in union_blob or term.lower() in union_tokens for term in group["expand"]):
            group_hits.append(group["name"])
    group_bonus = min(8.0, 2.0 * len(group_hits))
    visual_bonus, visual_notes = _visual_match_bonus(action, query_low)
    score = min(100.0, kw_score + token_score + desc_bonus + group_bonus + visual_bonus)
    if token_coverage >= 0.35:
        reasons.append(f"文案词段覆盖 {round(token_coverage * 100)}%")
    if visual_notes:
        reasons.append("画面属性吻合：" + "、".join(visual_notes))
    if desc_bonus >= 1.0:
        reasons.append("动作描述与文案相符")
    if not reasons:
        reasons.append("弱相关：建议读取动作条补充语义标注或手动选择动作")
    duration = float(action.get("duration") or 0.0)
    shortfall = round(max(0.0, target_duration - duration), 3)
    fit_ratio = min(1.0, duration / target_duration) if target_duration > 0 else 0.0
    duration_penalty = min(24.0, 14.0 * abs(duration - target_duration) / max(target_duration, 1.0))
    if abs(duration - target_duration) <= max(0.2, target_duration * 0.1):
        reasons.append("动作时长接近标的")
    if action.get("label_status") != "annotated":
        # Keep the signal near the top when no semantic label exists, but do
        # not make it override a strong visual/context match.
        if len(reasons) < 5:
            reasons.append("该动作尚无逐动作语义标注，建议看 strip.jpg 后补充")
    return {
        "clip_id": clip.get("id") or action.get("source_id"),
        "clip_title": clip.get("title") or action.get("clip_title") or "",
        "filename": clip.get("filename") or action.get("filename") or "",
        "action_id": action.get("id"),
        "action_label": f"{action.get('id')} · {action.get('clip_title') or clip.get('title') or ''} #{int(action.get('index_in_clip') or 1):02d}",
        "segment_id": action.get("id"),
        "source_in": float(action.get("cut_in") or 0.0),
        "source_out": float(action.get("cut_out") or 0.0),
        "source_duration": round(duration, 3),
        "speed": 1.0,
        "duration": round(duration, 3),
        "target_duration": round(target_duration, 3),
        "shortfall": shortfall,
        "fit_ratio": round(fit_ratio, 3),
        "score": round(score, 1),
        "rank_score": round(score - duration_penalty, 2),
        "duration_penalty": round(duration_penalty, 2),
        "reasons": reasons[:6],
        "description": action.get("description") or clip.get("description") or "",
        "tags": tags[:18],
        "note": "按动作单元匹配；入场/出点即动作切点，可手动微调" if action.get("cut_source", "").startswith("annotated") else "按动作单元匹配；自动拆分的边界可手动微调并补充标注",
        "has_audio": bool(clip.get("has_audio")),
        "action_still": action.get("still"),
        "keyframe_time": action.get("keyframe_time"),
        "motion_level": (action.get("motion") or {}).get("level", ""),
        "score_details": {
            "keyword": round(kw_score, 1), "token": round(token_score, 1),
            "description": round(desc_bonus, 1), "theme_groups": round(group_bonus, 1),
            "visual": round(visual_bonus, 1), "token_coverage": round(token_coverage, 3),
            "group_hits": group_hits, "visual_notes": visual_notes,
        },
    }


def rank_actions(
    action_bank: dict[str, Any],
    library: dict[str, Any],
    *,
    text: str,
    keywords: list[str] | None,
    target_duration: float = 3.0,
    limit: int = 8,
    exclude_action_id: str | None = None,
    exclude_clip_id: str | None = None,
    used_action_ids: list[str] | set[str] | None = None,
    used_clip_ids: list[str] | set[str] | None = None,
    reuse_action_penalty: float = 30.0,
    reuse_clip_penalty: float = 6.0,
    offset: int = 0,
) -> list[dict[str, Any]]:
    """Rank action units (not whole clips) for one script shot."""
    actions = action_bank.get("actions") or []
    if not actions:
        raise PreCutError("动作库为空，请先运行 precut actions --project <项目> 拆解动作。")
    clips = {c.get("id"): c for c in library.get("clips", [])}
    try:
        target = float(target_duration)
    except (TypeError, ValueError) as exc:
        raise PreCutError("target_duration 必须是数字。") from exc
    if target <= 0:
        target = 3.0
    active_groups = _active_query_groups(_lc(text) + " " + " ".join(_lc(k) for k in (keywords or [])))
    used_actions = set(used_action_ids or [])
    used_clips = set(used_clip_ids or [])
    candidates: list[dict[str, Any]] = []
    for action in actions:
        aid = action.get("id")
        cid = action.get("source_id")
        if exclude_action_id and aid == exclude_action_id:
            continue
        if exclude_clip_id and cid == exclude_clip_id:
            continue
        clip = clips.get(cid) or {"id": cid, "title": action.get("clip_title"), "filename": action.get("filename"), "tags": action.get("clip_tags") or [], "description": action.get("clip_description") or "", "has_audio": False}
        candidate = _score_action(action, clip, text=text, keywords=keywords or [], target_duration=target, active_groups=active_groups)
        reuse_penalty = 0.0
        if aid in used_actions:
            reuse_penalty += float(reuse_action_penalty)
        if cid in used_clips and aid not in used_actions:
            reuse_penalty += float(reuse_clip_penalty)
        candidate["reuse_penalty"] = reuse_penalty
        candidate["rank_score"] = round(float(candidate["rank_score"]) - reuse_penalty, 2)
        candidate["previously_used"] = aid in used_actions or cid in used_clips
        candidates.append(candidate)
    candidates.sort(key=lambda c: (-float(c["rank_score"]), -float(c["score"]), str(c.get("clip_id")), float(c.get("source_in") or 0.0)))
    start = max(0, int(offset))
    return candidates[start : start + max(1, int(limit))]


def _compact_action_candidate(candidate: dict[str, Any]) -> dict[str, Any]:
    keys = (
        "clip_id", "clip_title", "filename", "action_id", "action_label", "segment_id", "source_in", "source_out",
        "source_duration", "speed", "duration", "target_duration", "shortfall", "score", "rank_score",
        "reasons", "description", "tags", "note", "has_audio", "action_still", "keyframe_time", "motion_level",
    )
    return {k: copy.deepcopy(candidate.get(k)) for k in keys if k in candidate}


def _lower_list(items: Any) -> list[str]:
    if not isinstance(items, list):
        return []
    result: list[str] = []
    for item in items:
        text = str(item or "").strip().lower()
        if text and text not in result:
            result.append(text)
    return result


def _duplicates(items: list[str]) -> list[str]:
    result: list[str] = []
    for item in items:
        if item and item not in result:
            result.append(item)
    return result


def _score_candidate(
    clip: dict[str, Any],
    segment: dict[str, Any],
    *,
    text: str,
    keywords: list[str],
    target_duration: float,
    speed: float = 1.0,
) -> dict[str, Any]:
    kws = _duplicates([str(k).strip().lower() for k in keywords if str(k).strip()])
    q_tokens = _duplicates(query_tokens(" ".join(kws) + " " + str(text or "")))
    seg_tags = _lower_list(segment.get("tags"))
    clip_tags = _lower_list(clip.get("tags"))
    all_tags = _duplicates(seg_tags + clip_tags)
    tag_tokens = set(query_tokens(" ".join(all_tags)))
    title_text = f"{clip.get('title', '')} {Path(str(clip.get('filename', ''))).stem.replace('_', ' ')}".lower()
    title_tokens = set(query_tokens(title_text))
    desc_text = f"{clip.get('description', '')} {segment.get('description', '')}".lower()
    desc_tokens = set(query_tokens(desc_text))
    joined_tags = " | ".join(all_tags)

    raw = 0.0
    potential = 0.0
    reasons: list[str] = []
    for keyword in kws:
        potential += 16.0
        hit = 0.0
        if keyword in joined_tags:
            hit = 16.0
            reasons.append(f"标签命中「{keyword}」")
        elif keyword in title_text:
            hit = 9.0
            reasons.append(f"标题命中「{keyword}」")
        elif keyword in desc_text:
            hit = 7.0
            reasons.append(f"描述命中「{keyword}」")
        elif keyword in tag_tokens:
            hit = 9.0
            reasons.append(f"标签词段命中「{keyword}」")
        elif keyword in title_tokens:
            hit = 5.0
            reasons.append(f"标题词段命中「{keyword}」")
        elif keyword in desc_tokens:
            hit = 4.0
            reasons.append(f"描述词段命中「{keyword}」")
        raw += hit
    token_hits = 0
    for token in q_tokens:
        potential += 3.0
        if token in tag_tokens:
            raw += 3.0
            token_hits += 1
        elif token in title_tokens:
            raw += 1.8
            token_hits += 1
        elif token in desc_tokens:
            raw += 1.1
            token_hits += 1
    if potential <= 0:
        score = 0.0
    else:
        score = round(min(100.0, (raw / potential) * 100.0), 1)
    if q_tokens and not any("命中" in r for r in reasons):
        covered = round(100.0 * token_hits / len(q_tokens))
        if covered:
            reasons.append(f"文案关键词词段覆盖 {covered}%")
    if not reasons:
        reasons.append("没有关键词命中，仅为候选兜底")
    reasons = _duplicates(reasons)[:5]

    start = float(segment.get("start", 0.0))
    end = float(segment.get("end", float(clip["duration"])))
    available = max(0.0, end - start)
    needed = max(0.05, float(target_duration) * max(0.05, float(speed)))
    shortfall = 0.0
    if available + 1e-4 >= needed:
        source_in = start + max(0.0, (available - needed) / 2.0)
        source_out = source_in + needed
        fit_ratio = 1.0
        note = ""
    else:
        source_in = start
        source_out = end
        shortfall = round(max(0.0, (needed - available) / max(0.05, float(speed))), 3)
        fit_ratio = round(available / needed, 3) if needed else 1.0
        note = f"标注片段只有 {available:.2f}s，短于目标 {float(target_duration):.2f}s"
    source_in = round(max(0.0, source_in), 3)
    source_out = round(min(float(clip["duration"]), source_out), 3)
    if source_out - source_in < 0.05 and available >= 0.05:
        source_out = round(min(float(clip["duration"]), source_in + max(0.05, available)), 3)
    actual_duration = round((source_out - source_in) / max(0.05, float(speed)), 6)
    return {
        "clip_id": clip["id"],
        "clip_title": clip.get("title", clip.get("filename", clip["id"])),
        "filename": clip.get("filename", ""),
        "clip_duration": round(float(clip["duration"]), 3),
        "segment_id": segment.get("id"),
        "segment_start": round(start, 3),
        "segment_end": round(end, 3),
        "source_in": source_in,
        "source_out": source_out,
        "source_duration": round(source_out - source_in, 6),
        "speed": round(float(speed), 4),
        "duration": actual_duration,
        "target_duration": round(float(target_duration), 3),
        "shortfall": shortfall,
        "fit_ratio": fit_ratio,
        "score": score,
        "reasons": reasons,
        "description": segment.get("description", ""),
        "tags": _duplicates(list(segment.get("tags") or []) + list(clip.get("tags") or []))[:18],
        "note": note,
        "has_audio": bool(clip.get("has_audio")),
    }


def rank_candidates(
    library: dict[str, Any],
    *,
    text: str,
    keywords: list[str] | None,
    target_duration: float = 3.0,
    limit: int = 8,
    exclude_clip_id: str | None = None,
    avoid_clip_ids: list[str] | None = None,
) -> list[dict[str, Any]]:
    clips = library.get("clips", [])
    if not clips:
        raise PreCutError("素材库为空，请先运行 precut scan 或导入素材。")
    try:
        target = float(target_duration)
    except (TypeError, ValueError) as exc:
        raise PreCutError("target_duration 必须是数字。") from exc
    if target <= 0:
        target = 3.0
    avoid = set(avoid_clip_ids or [])
    candidates: list[dict[str, Any]] = []
    for clip in clips:
        if exclude_clip_id and clip["id"] == exclude_clip_id:
            continue
        segments = clip.get("segments") or [
            {"id": f"{clip['id']}-S01", "start": 0.0, "end": float(clip["duration"]), "description": clip.get("description", ""), "tags": clip.get("tags", [])}
        ]
        for segment in segments:
            candidate = _score_candidate(
                clip,
                segment,
                text=text,
                keywords=keywords or [],
                target_duration=target,
            )
            candidate["previously_used"] = clip["id"] in avoid
            candidates.append(candidate)
    # Semantic score first, then prefer footage that actually fits the target
    # duration, then a stable tie-breaker.
    candidates.sort(key=lambda c: (-c["score"], -c["fit_ratio"], c["clip_id"], c["source_in"]))
    # Keep the candidate list useful for the one-click "rematch" action: when
    # a nearly-as-relevant candidate actually satisfies the target duration,
    # put the fitting choices first instead of luring the user into a short
    # window just because it scored a couple of points higher. The automatic
    # storyboard builder applies the same policy explicitly.
    if candidates:
        top_score = float(candidates[0]["score"])
        strong_fitting = [
            c
            for c in candidates
            if float(c.get("shortfall") or 0.0) <= 0.001
            and c["score"] >= max(WEAK_SCORE_THRESHOLD, top_score * 0.78)
        ]
        if strong_fitting:
            chosen_ids = {id(c) for c in strong_fitting}
            candidates = strong_fitting + [c for c in candidates if id(c) not in chosen_ids]
    return candidates[: max(1, int(limit))]


def _compact_candidate(candidate: dict[str, Any]) -> dict[str, Any]:
    keys = (
        "clip_id",
        "clip_title",
        "filename",
        "segment_id",
        "source_in",
        "source_out",
        "source_duration",
        "speed",
        "duration",
        "target_duration",
        "shortfall",
        "score",
        "reasons",
        "description",
        "tags",
        "note",
    )
    return {k: copy.deepcopy(candidate.get(k)) for k in keys if k in candidate}


def build_storyboard(project_dir: Path, *, script: dict[str, Any] | None = None) -> dict[str, Any]:
    project_dir = Path(project_dir).resolve()
    project = ensure_project(project_dir)
    library = load_library(project_dir)
    action_bank = ensure_action_bank(project_dir)
    script = script or load_script(project_dir)
    settings = validate_settings(project.get("settings") or {})
    script_shots = _dedupe_shots(copy.deepcopy(script["shots"]), [])
    action_count = len(action_bank.get("actions") or [])
    # When the action bank is small relative to the shot count, avoid forcing
    # unrelated unused actions just to minimize reuse; keep semantic relevance
    # first and still spread usage where alternatives exist.
    scarce = action_count < len(script_shots) * 1.2
    reuse_action_penalty = 8.0 if scarce else 30.0
    reuse_clip_penalty = 2.0 if scarce else 6.0
    shots: list[dict[str, Any]] = []
    used_actions: set[str] = set()
    used_clips: set[str] = set()
    for index, script_shot in enumerate(script_shots, start=1):
        keywords = [str(k) for k in script_shot.get("keywords") or []]
        target = float(script_shot.get("target_duration") or 3.0)
        ranked = rank_actions(
            action_bank,
            library,
            text=script_shot.get("text", ""),
            keywords=keywords,
            target_duration=target,
            limit=max(100, action_count),
            used_action_ids=used_actions,
            used_clip_ids=used_clips,
            reuse_action_penalty=reuse_action_penalty,
            reuse_clip_penalty=reuse_clip_penalty,
        )
        if not ranked:
            raise PreCutError(f"没有可用素材匹配 {script_shot['id']}，请检查素材库。")
        chosen = ranked[0]
        used_actions.add(chosen["action_id"])
        used_clips.add(chosen["clip_id"])
        preference_note = ""
        if chosen.get("reuse_penalty"):
            preference_note = "已优先规避重复动作与重复素材"
        reasons = list(chosen.get("reasons") or [])
        if preference_note:
            reasons.append(preference_note)
        match_score = float(chosen.get("score") or 0.0)
        match = {
            "score": round(match_score, 1),
            "reasons": reasons[:6],
            "origin": "auto",
            "action_id": chosen.get("action_id"),
            "segment_id": chosen.get("segment_id"),
            "shortfall": chosen.get("shortfall", 0.0),
            "note": chosen.get("note", ""),
            "alternatives": [_compact_action_candidate(c) for c in ranked[: MATCH_ALTERNATIVE_LIMIT + 1] if c is not chosen][:MATCH_ALTERNATIVE_LIMIT],
        }
        shots.append(
            {
                "id": script_shot["id"],
                "heading": script_shot.get("heading", ""),
                "text": script_shot.get("text", ""),
                "narration": script_shot.get("narration", script_shot.get("text", "")),
                "keywords": keywords,
                "target_duration": round(target, 3),
                "source_id": chosen["clip_id"],
                "action_id": chosen["action_id"],
                "source_in": chosen["source_in"],
                "source_out": chosen["source_out"],
                "speed": float(chosen.get("speed") or 1.0),
                "audio": bool(settings.get("keep_audio", True)),
                "framing": {"mode": "crop", "focus_x": 0.5, "focus_y": 0.5},
                "action_still": chosen.get("action_still"),
                "match": match,
            }
        )
    storyboard = {
        "schema_version": 1,
        "tool": "PreCut",
        "title": script.get("title") or project.get("name") or "未命名脚本",
        "project_name": project.get("name"),
        "created_at": now_iso(),
        "updated_at": now_iso(),
        "revision": 1,
        "settings": settings,
        "shots": shots,
        "manual_notes": [],
    }
    return recompute_timeline(storyboard, library, settings)


def _normalize_keywords(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        items = re.split(r"[,，、;；/|｜\n]+", value)
    elif isinstance(value, list):
        items = value
    else:
        raise PreCutError("keywords 必须是字符串列表或逗号分隔的字符串。")
    result: list[str] = []
    for item in items:
        text = str(item).strip().lower()
        if text and text not in result:
            result.append(text[:40])
    return result[:16]


def _coerce_match(value: Any, previous_source: str | None = None) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {"score": 0.0, "reasons": ["手动调整素材"], "origin": "manual", "alternatives": []}
    try:
        score = clamp(float(value.get("score") or 0.0), 0.0, 100.0)
    except (TypeError, ValueError):
        score = 0.0
    reasons = [str(x)[:180] for x in value.get("reasons", [])][:6] if isinstance(value.get("reasons"), list) else []
    alternatives: list[dict[str, Any]] = []
    if isinstance(value.get("alternatives"), list):
        for candidate in value["alternatives"][: MATCH_ALTERNATIVE_LIMIT + 6]:
            if isinstance(candidate, dict) and candidate.get("clip_id"):
                alternatives.append(copy.deepcopy(candidate))
    result = {
        "score": round(score, 1),
        "reasons": reasons or (["手动调整素材"] if value.get("origin") != "auto" else ["已自动匹配"]),
        "origin": str(value.get("origin") or "manual"),
        "alternatives": alternatives,
    }
    for key in ("action_id", "action_label", "segment_id", "shortfall", "note"):
        if key in value:
            result[key] = value[key]
    return result


def normalize_storyboard(
    raw: dict[str, Any],
    *,
    library: dict[str, Any],
    settings: dict[str, Any],
    existing: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise PreCutError("storyboard 必须是对象。")
    raw_shots = raw.get("shots")
    if not isinstance(raw_shots, list) or not raw_shots:
        raise PreCutError("分镜至少需要保留 1 个镜头。")
    clips = {c["id"]: c for c in library.get("clips", [])}
    normalized_shots: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    next_id = 1
    for index, raw_shot in enumerate(raw_shots, start=1):
        if not isinstance(raw_shot, dict):
            raise PreCutError(f"第 {index} 个镜头必须是对象。")
        shot = copy.deepcopy(raw_shot)
        shot_id = str(shot.get("id") or "").strip()
        if not shot_id or shot_id in seen_ids:
            while f"S{next_id:03d}" in seen_ids:
                next_id += 1
            shot_id = f"S{next_id:03d}"
        seen_ids.add(shot_id)
        next_id = max(next_id, 1)
        source_id = str(shot.get("source_id") or "").strip()
        if source_id not in clips:
            raise PreCutError(f"{shot_id}: 素材 {source_id!r} 不存在，请从素材库重新选择。")
        clip = clips[source_id]
        duration = float(clip["duration"])
        try:
            source_in = finite_number(shot.get("source_in", 0.0), f"{shot_id}.source_in")
            source_out = finite_number(shot.get("source_out", min(duration, 3.0)), f"{shot_id}.source_out")
            speed = finite_number(shot.get("speed", 1.0), f"{shot_id}.speed")
            target = finite_number(shot.get("target_duration", 3.0), f"{shot_id}.target_duration")
        except PreCutError:
            raise
        if not 0.0 <= source_in < source_out <= duration + 0.051:
            raise PreCutError(f"{shot_id}: 源入出点 {source_in:.3f}–{source_out:.3f}s 超出 {source_id} 的 0–{duration:.3f}s，或入点不小于出点。")
        source_in = round(max(0.0, source_in), 3)
        source_out = round(min(duration, source_out), 3)
        if source_out - source_in < 0.05:
            raise PreCutError(f"{shot_id}: 选择片段过短（至少 0.05s）。")
        if not 0.5 <= speed <= 2.0:
            raise PreCutError(f"{shot_id}: 倍速须在 0.5×–2.0× 之间，当前为 {speed:g}×。")
        if not 0.2 <= target <= 300:
            raise PreCutError(f"{shot_id}: 目标时长须在 0.2–300 秒之间。")
        framing = shot.get("framing") if isinstance(shot.get("framing"), dict) else {}
        mode = str(framing.get("mode") or "crop")
        if mode not in {"crop", "blur_pad"}:
            raise PreCutError(f"{shot_id}: framing.mode 仅支持 crop 或 blur_pad。")
        try:
            fx = clamp(finite_number(framing.get("focus_x", 0.5), f"{shot_id}.focus_x"), 0.0, 1.0)
            fy = clamp(finite_number(framing.get("focus_y", 0.5), f"{shot_id}.focus_y"), 0.0, 1.0)
            audio = bool(shot.get("audio", settings.get("keep_audio", True))) and bool(settings.get("keep_audio", True))
        except PreCutError:
            raise
        keywords = _normalize_keywords(shot.get("keywords"))
        text_value = str(shot.get("text") or "").strip()
        heading = str(shot.get("heading") or "").strip() or (text_value[:18] + ("…" if len(text_value) > 18 else "")) or "新镜头"
        narration = str(shot.get("narration") if shot.get("narration") is not None else text_value).strip()
        match = _coerce_match(shot.get("match"))
        normalized_shots.append(
            {
                **shot,
                "id": shot_id,
                "order": index,
                "heading": heading[:200],
                "text": text_value[:5000],
                "narration": narration[:5000],
                "keywords": keywords,
                "target_duration": round(target, 3),
                "source_id": source_id,
                "source_in": source_in,
                "source_out": source_out,
                "speed": round(speed, 4),
                "audio": audio,
                "framing": {"mode": mode, "focus_x": round(fx, 3), "focus_y": round(fy, 3)},
                "match": match,
            }
        )
    base = copy.deepcopy(existing) if existing else {}
    for key in ("schema_version", "tool", "title", "project_name", "created_at", "updated_at", "revision", "manual_notes"):
        if key in raw and key not in {"schema_version", "tool"}:
            base[key] = raw[key]
    base.setdefault("schema_version", 1)
    base["tool"] = "PreCut"
    base.setdefault("created_at", now_iso())
    base["updated_at"] = now_iso()
    base["settings"] = copy.deepcopy(settings)
    base["shots"] = normalized_shots
    return recompute_timeline(base, library, settings)


def recompute_timeline(storyboard: dict[str, Any], library: dict[str, Any], settings: dict[str, Any]) -> dict[str, Any]:
    clips = {c["id"]: c for c in library.get("clips", [])}
    cursor = 0.0
    uses: dict[str, list[str]] = {}
    weak = 0
    short = 0
    long = 0
    for index, shot in enumerate(storyboard.get("shots", []), start=1):
        shot["order"] = index
        clip = clips.get(shot["source_id"], {})
        src_dur = max(0.0, float(shot["source_out"]) - float(shot["source_in"]))
        duration = round(src_dur / float(shot["speed"]), 6)
        shot["timeline_in"] = round(cursor, 6)
        shot["timeline_out"] = round(cursor + duration, 6)
        shot["duration"] = duration
        shot["source_duration"] = round(src_dur, 6)
        shot["target_duration"] = round(float(shot.get("target_duration", 3.0)), 3)
        shot["source_title"] = clip.get("title", shot["source_id"])
        shot["source_filename"] = clip.get("filename", "")
        shot["clip_duration"] = round(float(clip.get("duration", 0.0)), 3)
        shot["clip_has_audio"] = bool(clip.get("has_audio", False))
        cursor = shot["timeline_out"]
        uses.setdefault(shot["source_id"], []).append(shot["id"])
        match = shot.get("match") if isinstance(shot.get("match"), dict) else {}
        try:
            score = float(match.get("score") or 0.0)
        except (TypeError, ValueError):
            score = 0.0
        flags: list[str] = []
        if score < WEAK_SCORE_THRESHOLD:
            flags.append("weak_match")
            weak += 1
        if duration + 0.051 < shot["target_duration"]:
            flags.append("short_clip")
            shot["shortfall"] = round(shot["target_duration"] - duration, 3)
            short += 1
        else:
            shot["shortfall"] = 0.0
        overage = max(0.0, duration - shot["target_duration"])
        if overage > max(0.2, shot["target_duration"] * 0.1):
            flags.append("long_clip")
            long += 1
            shot["overage"] = round(overage, 3)
        else:
            shot["overage"] = 0.0
        shot["flags"] = flags
        shot["status"] = "needs_review" if flags else "ready"
    total = round(cursor, 6)
    reused = {cid: ids for cid, ids in uses.items() if len(ids) > 1}
    warnings: list[str] = []
    if weak:
        warnings.append(f"{weak} 个镜头的素材匹配得分偏低，请点开镜头核对文案与画面，必要时手动替换素材。")
    if short:
        warnings.append(f"{short} 个镜头所选素材短于目标时长，可换更长的素材或调整目标时长/倍速。")
    if long:
        warnings.append(f"{long} 个镜头所选动作长于目标时长，可调高倍速、换更短动作或调整目标时长。")
    if reused:
        reuse_text = "、".join(f"{cid}（用于 {'、'.join(ids)}）" for cid, ids in sorted(reused.items()))
        warnings.append(f"有素材被多个镜头复用：{reuse_text}。若无复用意图，请手动替换。")
    if not storyboard.get("shots"):
        warnings.append("分镜为空。")
    project_settings = settings or {}
    summary = {
        "shot_count": len(storyboard.get("shots", [])),
        "total_duration": round(total, 3),
        "target_duration_sum": round(sum(float(s.get("target_duration", 0.0)) for s in storyboard.get("shots", [])), 3),
        "weak_count": weak,
        "short_count": short,
        "long_count": long,
        "unique_clip_count": len(uses),
        "reused_clip_count": len(reused),
        "reused_clips": sorted(reused),
        "clip_usage": {cid: ids for cid, ids in sorted(uses.items())},
        "output": {
            "width": project_settings.get("width"),
            "height": project_settings.get("height"),
            "fps": project_settings.get("fps"),
            "aspect_ratio": project_settings.get("aspect_ratio"),
            "video_bitrate_kbps": project_settings.get("video_bitrate_kbps"),
        },
        "script_char_count": sum(len(str(s.get("text", ""))) for s in storyboard.get("shots", [])),
    }
    storyboard["summary"] = summary
    storyboard["warnings"] = warnings
    # The UI will use this stable index for reorder/remove operations.
    for i, shot in enumerate(storyboard.get("shots", [])):
        shot["order"] = i + 1
    return storyboard


def save_storyboard(
    project_dir: Path,
    storyboard: dict[str, Any],
    *,
    expected_revision: int | None = None,
    bump_revision: bool = True,
) -> dict[str, Any]:
    project_dir = Path(project_dir).resolve()
    ensure_project(project_dir)
    target = project_dir / "storyboard" / "storyboard.json"
    history_dir = project_dir / "storyboard" / "history"
    history_dir.mkdir(parents=True, exist_ok=True)
    current_revision = 0
    if target.is_file():
        current = read_json(target)
        current_revision = int(current.get("revision") or 0)
        if expected_revision is not None and current_revision != int(expected_revision):
            raise PreCutError(f"分镜已在别处更新（当前版本 r{current_revision}）。请刷新页面后再保存，以免覆盖修改。")
        backup = history_dir / f"storyboard-r{current_revision:04d}.json"
        if not backup.exists():
            shutil.copy2(target, backup)
    elif expected_revision is not None and int(expected_revision) != 0:
        raise PreCutError("分镜文件不存在，无法按指定版本保存。")
    storyboard = copy.deepcopy(storyboard)
    storyboard["revision"] = current_revision + 1 if bump_revision else int(storyboard.get("revision") or current_revision or 1)
    storyboard["updated_at"] = now_iso()
    storyboard["tool"] = "PreCut"
    storyboard.setdefault("schema_version", 1)
    write_json(target, storyboard)
    # Keep a bounded history so manual adjustments never destroy the trail.
    backups = sorted(history_dir.glob("storyboard-r*.json"), key=lambda p: p.name)
    for stale in backups[:-40]:
        try:
            stale.unlink()
        except OSError:
            pass
    return storyboard


def write_initial_storyboard(project_dir: Path) -> dict[str, Any]:
    project_dir = Path(project_dir).resolve()
    ensure_project(project_dir)
    library = load_library(project_dir)
    script = load_script(project_dir)
    storyboard = build_storyboard(project_dir, script=script)
    return save_storyboard(project_dir, storyboard, bump_revision=False)


def load_storyboard(project_dir: Path) -> dict[str, Any]:
    path = Path(project_dir) / "storyboard" / "storyboard.json"
    if not path.is_file():
        raise PreCutError("尚未生成分镜；请先运行 precut match。")
    return read_json(path)


def save_manual_edit(project_dir: Path, payload: dict[str, Any]) -> dict[str, Any]:
    project_dir = Path(project_dir).resolve()
    project = ensure_project(project_dir)
    library = load_library(project_dir)
    settings = validate_settings(project.get("settings") or {})
    current_path = project_dir / "storyboard" / "storyboard.json"
    if not current_path.is_file():
        raise PreCutError("尚未生成分镜；请先运行 precut match。")
    existing = read_json(current_path)
    expected = payload.get("expected_revision")
    if expected is not None and int(expected) != int(existing.get("revision") or 0):
        raise PreCutError(f"分镜已在别处更新（当前版本 r{existing.get('revision')}）。请刷新页面后再保存。")
    raw = payload.get("storyboard") if isinstance(payload.get("storyboard"), dict) else payload
    merged = copy.deepcopy(existing)
    if isinstance(raw, dict):
        for key in ("title", "manual_notes"):
            if key in raw:
                merged[key] = raw[key]
        if "shots" in raw:
            merged["shots"] = raw["shots"]
    normalized = normalize_storyboard(merged, library=library, settings=settings, existing=existing)
    normalized["revision"] = int(existing.get("revision") or 0) + 1
    normalized["updated_at"] = now_iso()
    save_storyboard(project_dir, normalized, expected_revision=int(existing.get("revision") or 0), bump_revision=False)
    return normalized
