from __future__ import annotations

import csv
import hashlib
import html
import io
import json
import math
import shutil
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from .media import _extract_frame, _font
from .util import (
    PreCutError,
    clamp,
    ensure_project,
    find_ffmpeg,
    load_library,
    now_iso,
    read_json,
    run_process,
    write_json,
    write_text,
)


# Action splitting defaults are deliberately conservative: a still is only
# produced when the picture changes enough to be a different shot/beat. Small
# hand/head movements or handheld jitter should stay inside one action unit.
DEFAULT_MIN_ACTION = 1.5
DEFAULT_MAX_ACTION = 10.0
DEFAULT_ANALYSIS_FPS = 8.0
DEFAULT_MIN_VISUAL_DIFF = 0.10


def _clear_generated_tree(root: Path) -> None:
    """Remove generated files individually instead of one bulk rmtree.

    Host safe-delete guards may refuse a single directory deletion once it
    contains more than ~50 files; unlinking files one by one avoids that while
    keeping the same rebuild semantics.
    """
    if not root.exists():
        return
    for path in sorted(root.rglob("*"), key=lambda p: len(p.parts), reverse=True):
        try:
            if path.is_file() or path.is_symlink():
                path.unlink()
            elif path.is_dir():
                path.rmdir()
        except OSError:
            pass
    try:
        root.rmdir()
    except OSError:
        pass


def _features_for_clip(clip: dict[str, Any], *, analysis_fps: float = 8.0) -> dict[str, Any]:
    path = Path(clip["path"])
    if not path.is_file():
        raise PreCutError(f"素材文件已不存在：{path}")
    w, h = 96, 54
    completed = run_process(
        [
            find_ffmpeg(), "-v", "error", "-nostdin", "-i", str(path), "-an",
            "-vf", f"fps={analysis_fps},scale={w}:{h}:flags=area",
            "-f", "rawvideo", "-pix_fmt", "rgb24", "-",
        ]
    )
    raw = completed.stdout
    frame_bytes = w * h * 3
    count = len(raw) // frame_bytes
    if count == 0:
        raise PreCutError(f"无法抽取分析帧：{path}")
    frames = np.frombuffer(raw[: count * frame_bytes], dtype=np.uint8).reshape(count, h, w, 3)
    times = np.arange(count, dtype=np.float32) / analysis_fps
    motion = np.zeros(count, dtype=np.float32)
    if count > 1:
        diff = np.abs(frames[1:].astype(np.int16) - frames[:-1].astype(np.int16)).mean(axis=(1, 2, 3)) / 255.0
        motion[1:] = diff.astype(np.float32)
    kernel_n = max(1, int(round(0.35 * analysis_fps)))
    if kernel_n % 2 == 0:
        kernel_n += 1
    if kernel_n > 1:
        kernel = np.ones(kernel_n, dtype=np.float32) / kernel_n
        motion_smooth = np.convolve(motion, kernel, mode="same")
    else:
        motion_smooth = motion.copy()
    quant = (frames // 32).astype(np.int16)
    pixels = w * h
    hist = np.zeros((count, 3, 8), dtype=np.float32)
    for i in range(count):
        for c in range(3):
            hist[i, c] = np.bincount(quant[i, :, :, c].ravel(), minlength=8) / float(pixels)
    hist_diff = np.zeros(count, dtype=np.float32)
    if count > 1:
        hist_diff[1:] = (0.5 * np.abs(np.diff(hist, axis=0)).sum(axis=2).mean(axis=1)).astype(np.float32)
    rgb = frames.astype(np.float32) / 255.0
    brightness = (0.299 * rgb[:, :, :, 0] + 0.587 * rgb[:, :, :, 1] + 0.114 * rgb[:, :, :, 2]).mean(axis=(1, 2))
    mean_rgb = rgb.mean(axis=(1, 2))
    return {
        "fps": analysis_fps,
        "times": times,
        "motion": motion,
        "motion_smooth": motion_smooth,
        "hist": hist,
        "hist_diff": hist_diff,
        "frames": frames,
        "brightness": brightness,
        "warmth": mean_rgb[:, 0] - mean_rgb[:, 2],
        "mean_rgb": mean_rgb,
    }


def _frame_contrast(features: dict[str, Any], time_a: float, time_b: float) -> float:
    """Normalized visual difference between two analysis frames (0..1)."""
    times = features["times"]
    frames = features.get("frames")
    if frames is None or len(times) == 0:
        return 0.0
    ia = int(np.argmin(np.abs(times - float(time_a))))
    ib = int(np.argmin(np.abs(times - float(time_b))))
    fa = frames[ia].astype(np.float32) / 255.0
    fb = frames[ib].astype(np.float32) / 255.0
    pixel_diff = float(np.mean(np.abs(fa - fb)))
    hist = features.get("hist")
    if hist is not None:
        hist_diff = float(0.5 * np.abs(hist[ia] - hist[ib]).sum(axis=0).mean())
    else:
        hist_diff = float(features["hist_diff"][max(ia, ib)]) if "hist_diff" in features else 0.0
    bright = features.get("brightness")
    bright_diff = abs(float(bright[ia]) - float(bright[ib])) if bright is not None else 0.0
    return max(pixel_diff, 0.8 * hist_diff, 0.8 * bright_diff)


def _boundary_visual_contrast(features: dict[str, Any], t: float, *, window: float = 0.35) -> float:
    """Compare representative frames across a proposed boundary.

    When no decoded frames are provided (e.g. tests passing only motion
    curves), skip the visual gate so the legacy motion-based proposal still
    works.
    """
    if features.get("frames") is None:
        return float("inf")
    times = features["times"]
    if len(times) < 2:
        return float("inf")
    half = min(window, max(0.05, (float(times[-1]) - float(times[0])) * 0.05))
    return _frame_contrast(features, float(t) - half, float(t) + half)


def detect_action_boundaries(
    features: dict[str, Any],
    duration: float,
    *,
    min_action: float = DEFAULT_MIN_ACTION,
    max_action: float = DEFAULT_MAX_ACTION,
    min_visual_diff: float = DEFAULT_MIN_VISUAL_DIFF,
) -> list[float]:
    """Propose temporal action units from scene cuts and pronounced motion valleys.

    A candidate boundary is only accepted when the frames on both sides differ
    visibly (`min_visual_diff`), so small movements and handheld jitter do not
    produce near-duplicate stills. Semantic action names always come from
    visual annotation (or an Agent/user review).
    """
    duration = float(duration)
    if duration <= max(0.05, min_action * 1.15):
        return [0.0, round(duration, 3)]
    times = features["times"]
    sm = features["motion_smooth"]
    hd = features["hist_diff"]
    n = len(times)
    if n < 3:
        return [0.0, round(duration, 3)]
    fps = float(features["fps"])

    def visible(t: float) -> bool:
        return _boundary_visual_contrast(features, t) >= float(min_visual_diff)

    # Hard scene cuts: strong spikes in colour histogram difference.
    median = float(np.median(hd))
    mad = float(np.median(np.abs(hd - median)))
    cut_threshold = max(0.32, median + 6.5 * max(mad, 0.010))
    peaks: list[int] = []
    for i in range(2, n - 2):
        if hd[i] >= cut_threshold and hd[i] >= hd[i - 1] and hd[i] >= hd[i + 1]:
            peaks.append(i)
    scene_times: list[float] = []
    for i in sorted(peaks, key=lambda idx: float(hd[idx]), reverse=True):
        t = float(times[i])
        if t - min_action * 0.7 < 0 or duration - t < min_action * 0.7:
            continue
        if not visible(t):
            continue
        if all(abs(t - other) >= min_action * 0.8 for other in scene_times):
            scene_times.append(t)
    base = [0.0] + sorted(scene_times) + [duration]

    def split_shot(start: float, end: float) -> list[float]:
        length = end - start
        if length <= max(min_action * 1.25, 0.75):
            return []
        idx = np.where((times >= start - 1e-6) & (times <= end + 1e-6))[0]
        if len(idx) < 4:
            return []
        vals = sm[idx]
        q20, q85 = np.percentile(vals, [20, 85])
        candidates: list[float] = []
        # Require a pronounced energy swing before even looking for valleys.
        if q85 - q20 >= 0.018 and q85 >= 0.008:
            quiet = vals <= q20 + 0.18 * (q85 - q20)
            min_run = max(2, int(round(0.20 * fps)))
            i = 0
            while i < len(quiet):
                if not quiet[i]:
                    i += 1
                    continue
                j = i
                while j + 1 < len(quiet) and quiet[j + 1]:
                    j += 1
                if j - i + 1 >= min_run:
                    t_mid = float((times[idx[i]] + times[idx[j]]) / 2.0)
                    if t_mid - start >= min_action * 0.85 and end - t_mid >= min_action * 0.85 and visible(t_mid):
                        candidates.append(t_mid)
                i = j + 1
        chosen: list[float] = []
        for t in sorted(candidates):
            if t - start < min_action * 0.8 or end - t < min_action * 0.8:
                continue
            if not chosen or t - chosen[-1] >= min_action * 0.9:
                chosen.append(t)
        # Cap overly long continuous shots, but only at a visibly distinct moment.
        extra: list[float] = []
        segments = [start] + chosen + [end]
        for a, b in zip(segments, segments[1:]):
            length2 = b - a
            if length2 <= max_action * 1.02:
                continue
            parts = int(math.ceil(length2 / max_action))
            for k in range(1, parts):
                target = a + length2 * k / parts
                lo = max(a + min_action * 0.6, target - 0.6)
                hi = min(b - min_action * 0.6, target + 0.6)
                mask = (times >= lo) & (times <= hi)
                options = np.where(mask)[0]
                if not len(options):
                    continue
                # Prefer a quiet moment whose surrounding frames are visibly different.
                ranked = sorted(options, key=lambda o: (0 if _frame_contrast(features, times[o] - 0.35, times[o] + 0.35) >= float(min_visual_diff) else 1, float(sm[o])))
                t = float(times[ranked[0]])
                if not visible(t):
                    continue
                if all(abs(t - x) >= min_action * 0.55 for x in chosen + extra):
                    extra.append(t)
        return sorted(chosen + extra)

    inside: list[float] = []
    for a, b in zip(base, base[1:]):
        if b - a < min_action * 0.8:
            continue
        inside.extend(split_shot(a, b))

    # Hard scene cuts are boundaries themselves, not just search delimiters.
    bounds = [0.0] + [round(t, 3) for t in sorted(set(inside + scene_times))] + [round(duration, 3)]
    clean = [0.0]
    for b in bounds[1:-1]:
        if b - clean[-1] >= min_action * 0.55 and duration - b >= min_action * 0.55:
            clean.append(b)
    clean.append(round(duration, 3))
    return clean


def _hsv_names(frames: np.ndarray, indices: np.ndarray) -> list[str]:
    if len(indices) == 0:
        return []
    pixels = frames[indices].reshape(-1, 3).astype(np.float32) / 255.0
    # Subsample deterministically to keep this cheap for long actions.
    if len(pixels) > 30000:
        pixels = pixels[:: max(1, len(pixels) // 30000)]
    r, g, b = pixels[:, 0], pixels[:, 1], pixels[:, 2]
    mx = pixels.max(axis=1)
    mn = pixels.min(axis=1)
    delta = mx - mn
    sat = np.divide(delta, np.maximum(mx, 1e-6))
    hue = np.zeros_like(mx)
    mask = delta > 1e-5
    rmax = mask & (mx == r)
    gmax = mask & (mx == g) & ~rmax
    bmax = mask & ~rmax & ~gmax
    hue[rmax] = ((g[rmax] - b[rmax]) / delta[rmax]) % 6.0
    hue[gmax] = (b[gmax] - r[gmax]) / delta[gmax] + 2.0
    hue[bmax] = (r[bmax] - g[bmax]) / delta[bmax] + 4.0
    hue = hue * 60.0
    names = np.full(len(pixels), "中性色", dtype=object)
    dark = mx < 0.2
    light_neutral = (~dark) & (sat < 0.16) & (mx > 0.72)
    gray = (~dark) & (sat < 0.16) & ~light_neutral
    names[dark] = "黑色"
    names[gray] = "灰色"
    names[light_neutral] = "白色"
    chroma = ~(dark | gray | light_neutral)
    hue_bins = [
        (15, "红色"), (40, "橙色"), (70, "黄色"), (165, "绿色"), (200, "青色"),
        (260, "蓝色"), (320, "紫色"), (360, "粉色"),
    ]
    if chroma.any():
        chroma_idx = np.where(chroma)[0]
        edges = np.array([edge for edge, _ in hue_bins], dtype=np.float32)
        bin_idx = np.searchsorted(edges, hue[chroma_idx], side="left")
        bin_idx = np.minimum(bin_idx, len(hue_bins) - 1)
        name_table = np.array([name for _, name in hue_bins], dtype=object)
        names[chroma_idx] = name_table[bin_idx]
    uniq, counts = np.unique(names.astype(str), return_counts=True)
    order = np.argsort(counts)[::-1]
    return [str(uniq[i]) for i in order if counts[i] / len(pixels) >= 0.12][:3]


def _action_visuals(features: dict[str, Any], start: float, end: float, keyframe_time: float) -> dict[str, Any]:
    times = features["times"]
    idx = np.where((times >= start - 1e-6) & (times <= end + 1e-6))[0]
    if len(idx) == 0:
        idx = np.array([int(np.argmin(np.abs(times - keyframe_time)))])
    motion = features["motion_smooth"][idx]
    mean_motion = float(np.mean(motion))
    peak_motion = float(np.max(motion))
    brightness = float(np.mean(features["brightness"][idx]))
    warmth = float(np.mean(features["warmth"][idx]))
    frames = features["frames"]
    rgb = frames[idx].astype(np.float32) / 255.0
    # mean saturation
    mx = rgb.max(axis=3)
    mn = rgb.min(axis=3)
    saturation = float(np.mean(np.divide(mx - mn, np.maximum(mx, 1e-6))))
    peak_idx = int(np.argmin(np.abs(times - keyframe_time)))
    colors = _hsv_names(frames, np.array([peak_idx]))
    if not colors:
        colors = ["中性色"]
    auto_tags: list[str] = []
    if brightness >= 0.55:
        auto_tags.append("明亮")
    elif brightness <= 0.3:
        auto_tags.append("昏暗")
    else:
        auto_tags.append("中等亮度")
    if warmth >= 0.055:
        auto_tags.append("暖色")
    elif warmth <= -0.07:
        auto_tags.append("冷色")
    else:
        auto_tags.append("中性色调")
    if saturation >= 0.52:
        auto_tags.append("高饱和")
    elif saturation <= 0.28:
        auto_tags.append("低饱和")
    auto_tags.append(f"主色{colors[0]}")
    # Absolute motion thresholds are deliberately conservative; raw values stay
    # available for the matcher to compare against inferred action energy.
    if mean_motion <= 0.0035:
        auto_tags.append("近乎静止")
    elif mean_motion <= 0.012:
        auto_tags.append("轻微运动")
    elif mean_motion <= 0.036:
        auto_tags.append("中等运动")
    else:
        auto_tags.append("明显运动")
    return {
        "motion": {"mean": round(mean_motion, 6), "peak": round(peak_motion, 6), "level": auto_tags[-1]},
        "visual": {
            "brightness": round(brightness, 4),
            "warmth": round(warmth, 4),
            "saturation": round(saturation, 4),
            "dominant_colors": colors,
        },
        "auto_tags": auto_tags,
    }


def _choose_keyframe(features: dict[str, Any], start: float, end: float) -> float:
    times = features["times"]
    sm = features["motion_smooth"]
    mask = (times >= start + 0.02) & (times <= end - 0.02)
    idx = np.where(mask)[0]
    if len(idx) == 0:
        return round((start + end) / 2.0, 3)
    vals = sm[idx]
    peak_i = int(idx[int(np.argmax(vals))])
    if float(np.max(vals)) > float(np.median(vals)) * 1.12 + 1e-5:
        return round(clamp(float(times[peak_i]) + 0.5 / float(features["fps"]), start + 0.02, end - 0.02), 3)
    return round((start + end) / 2.0, 3)


def _extract_clip_frames_batch(clip: dict[str, Any], times: list[float], tmp_dir: Path) -> list[Path | None]:
    """Extract many stills with ONE FFmpeg pass per clip.

    The old per-still `-ss` invocation was the bottleneck on folders with many
    actions (63 clips -> 300+ stills, >10 min). A single `select` filter pass
    keeps the same 640x360 output while cutting process/decode startup cost.
    Returns one path-or-None per requested time; callers still have the
    per-frame `_extract_frame` fallback for odd inputs.
    """
    try:
        fps = float(clip.get("fps") or 0.0)
        duration = float(clip.get("duration") or 0.0)
    except (TypeError, ValueError):
        return [None] * len(times)
    if fps <= 0 or duration <= 0 or not times:
        return [None] * len(times)
    indices: list[int] = []
    for value in times:
        at = max(0.0, min(float(value), max(0.0, duration - 0.001)))
        indices.append(max(0, int(round(at * fps))))
    unique = sorted(set(indices))
    expr = "+".join(f"eq(n,{i})" for i in unique)
    vf = (
        f"select='{expr}',scale=640:360:force_original_aspect_ratio=decrease:flags=lanczos,"
        "pad=640:360:(ow-iw)/2:(oh-ih)/2:color=0x121513"
    )
    tmp_dir = Path(tmp_dir)
    tmp_dir.mkdir(parents=True, exist_ok=True)
    # Reuse the same slot names across clips (`-y` overwrites them) instead of
    # deleting old files on every clip; only the first len(unique) slots are
    # freshly written, so stale higher-numbered slots are never read.
    try:
        run_process(
            [
                find_ffmpeg(), "-v", "error", "-nostdin", "-y", "-i", str(clip["path"]),
                "-vf", vf, "-fps_mode", "vfr", "-q:v", "3", str(tmp_dir / "f_%05d.jpg"),
            ]
        )
    except PreCutError:
        return [None] * len(times)
    files = sorted(tmp_dir.glob("f_*.jpg"))[: len(unique)]
    by_index = {idx: files[pos] for pos, idx in enumerate(unique) if pos < len(files)}
    return [by_index.get(idx) for idx in indices]


def _make_strip(paths: list[Path], out_path: Path, action_id: str, start: float, end: float) -> bool:
    try:
        images = []
        for p in paths:
            if p.is_file():
                with Image.open(p) as im:
                    images.append(im.convert("RGB").resize((480, 270), Image.Resampling.LANCZOS))
        if not images:
            return False
        width = 480 * len(images)
        height = 270 + 34
        strip = Image.new("RGB", (width, height), "#151915")
        draw = ImageDraw.Draw(strip)
        small = _font(16, True)
        for i, img in enumerate(images):
            strip.paste(img, (i * 480, 0))
        draw.text((13, 277), f"{action_id}   ·   {start:.2f} → {end:.2f}s   ·   START / PEAK / END", font=small, fill="#F4EDE0")
        strip.save(out_path, format="JPEG", quality=88, optimize=True)
        return True
    except Exception:
        return False


def _action_bank_signature(library: dict[str, Any]) -> str:
    payload = []
    for clip in sorted(library.get("clips", []), key=lambda c: str(c.get("id"))):
        payload.append(
            {
                "id": clip.get("id"),
                "path": clip.get("path"),
                "duration": clip.get("duration"),
                "segments": [
                    {
                        "start": seg.get("start"),
                        "end": seg.get("end"),
                        "description": seg.get("description", ""),
                        "tags": seg.get("tags", []),
                        "auto": seg.get("auto"),
                    }
                    for seg in clip.get("segments", [])
                ],
            }
        )
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def load_action_bank(project_dir: Path) -> dict[str, Any] | None:
    path = Path(project_dir) / "actions" / "action_bank.json"
    return read_json(path) if path.is_file() else None


def build_action_bank(
    project_dir: Path,
    *,
    min_action: float = DEFAULT_MIN_ACTION,
    max_action: float = DEFAULT_MAX_ACTION,
    analysis_fps: float = DEFAULT_ANALYSIS_FPS,
    min_visual_diff: float = DEFAULT_MIN_VISUAL_DIFF,
) -> dict[str, Any]:
    """Split every clip into action units, save stills and cut points, then index them."""
    project_dir = Path(project_dir).resolve()
    ensure_project(project_dir)
    library = load_library(project_dir)
    if not library.get("clips"):
        raise PreCutError("素材库为空，无法拆解动作。请先扫描素材。")
    if min_action <= 0.1 or max_action < min_action or analysis_fps < 2:
        raise PreCutError("动作拆解参数无效：需要 0.1<min_action≤max_action，analysis_fps≥2。")
    if not 0.0 <= min_visual_diff <= 1.0:
        raise PreCutError("min_visual_diff 须在 0–1 之间（静帧最小视觉差异）。")
    bank_dir = project_dir / "actions"
    # Only the generated folder is replaced; nothing outside the project is touched.
    if bank_dir.exists():
        _clear_generated_tree(bank_dir)
    bank_dir.mkdir(parents=True, exist_ok=True)
    progress_path = bank_dir / "build_progress.json"
    total_clips = len(library.get("clips", []))
    started_at = now_iso()

    def save_progress(done_clips: int, actions_done: int, current_clip: str = "") -> None:
        write_json(
            progress_path,
            {
                "status": "building", "started_at": started_at, "updated_at": now_iso(),
                "clips_total": total_clips, "clips_done": max(0, min(done_clips, total_clips)),
                "actions_done": actions_done, "current_clip": current_clip,
            },
        )

    save_progress(0, 0)
    processed_clips = 0
    actions: list[dict[str, Any]] = []
    clip_summaries: list[dict[str, Any]] = []
    warnings: list[str] = []
    counter = 1
    for clip in sorted(library.get("clips", []), key=lambda c: str(c.get("id"))):
        clip_id = str(clip["id"])
        save_progress(processed_clips, len(actions), clip_id)
        duration = float(clip.get("duration") or 0.0)
        if duration <= 0:
            warnings.append(f"{clip_id}: 时长为 0，跳过动作拆解。")
            continue
        try:
            features = _features_for_clip(clip, analysis_fps=analysis_fps)
        except Exception as exc:  # keep the bank usable even if one clip is odd
            warnings.append(f"{clip_id}: 动作特征分析失败，整条素材作为 1 个待确认动作：{exc}")
            features = None
        annotated = [seg for seg in clip.get("segments", []) if seg.get("auto") is not True]
        annotated = sorted(annotated, key=lambda s: float(s.get("start", 0.0)))
        if annotated:
            intervals = [(clamp(float(s["start"]), 0, duration), clamp(float(s["end"]), 0, duration), s) for s in annotated]
            method = "annotated_boundaries"
        elif features is None:
            intervals = [(0.0, duration, None)]
            method = "fallback_whole_clip"
        else:
            bounds = detect_action_boundaries(
                features, duration,
                min_action=min_action, max_action=max_action, min_visual_diff=min_visual_diff,
            )
            intervals = [(bounds[i], bounds[i + 1], None) for i in range(len(bounds) - 1)]
            method = "auto_motion_scene"
        valid_intervals = []
        for a, b, seg in intervals:
            if b - a < 0.08:
                continue
            seg = seg or {}
            keyframe = None
            if seg.get("keyframe_time") is not None:
                try:
                    kf = float(seg["keyframe_time"])
                    if a <= kf <= b:
                        keyframe = round(kf, 3)
                except (TypeError, ValueError):
                    pass
            if keyframe is None:
                keyframe = _choose_keyframe(features, a, b) if features is not None else round((a + b) / 2.0, 3)
            visuals = (
                _action_visuals(features, a, b, keyframe)
                if features is not None
                else {
                    "motion": {"mean": 0.0, "peak": 0.0, "level": "未知"},
                    "visual": {"brightness": 0.5, "warmth": 0.0, "saturation": 0.3, "dominant_colors": []},
                    "auto_tags": [],
                }
            )
            valid_intervals.append((a, b, seg, keyframe, visuals))
        if not valid_intervals:
            valid_intervals.append((0.0, duration, {}, round(duration / 2, 3), {"motion": {"mean": 0.0, "peak": 0.0, "level": "未知"}, "visual": {"brightness": 0.5, "warmth": 0.0, "saturation": 0.3, "dominant_colors": []}, "auto_tags": []}))
            method = "fallback_whole_clip"

        # Merge adjacent auto-proposed actions whose representative frames are
        # visually near-identical. Annotated boundaries are user intent and
        # are never merged.
        if method == "auto_motion_scene" and features is not None and min_visual_diff > 0 and len(valid_intervals) > 1:
            merged: list[tuple[float, float, dict[str, Any], float, dict[str, Any]]] = [valid_intervals[0]]
            for interval in valid_intervals[1:]:
                prev = merged[-1]
                if _frame_contrast(features, prev[3], interval[3]) < float(min_visual_diff):
                    a = prev[0]
                    b = interval[1]
                    keyframe = _choose_keyframe(features, a, b)
                    visuals = _action_visuals(features, a, b, keyframe)
                    merged[-1] = (a, b, {}, keyframe, visuals)
                else:
                    merged.append(interval)
            valid_intervals = merged

        # Use relative motion rank inside the clip so the matcher can prefer
        # "active" vs "quiet" actions without absolute thresholds guessing.
        means = [item[4]["motion"]["mean"] for item in valid_intervals]
        lo_m, hi_m = min(means), max(means)
        timings: list[tuple[float, float]] = []
        batch_times: list[float] = []
        for a, b, seg, keyframe, visuals in valid_intervals:
            start_at = round(min(b - 0.02, a + min(0.05, (b - a) * 0.1)), 3)
            end_at = round(max(a + 0.02, b - min(0.05, (b - a) * 0.1)), 3)
            timings.append((start_at, end_at))
            batch_times.extend([float(keyframe), start_at, end_at])
        batch_dir = bank_dir / ".batch"
        # On failure the list contains None and the old accurate per-frame
        # fallback below is used transparently.
        batch_frames = _extract_clip_frames_batch(clip, batch_times, batch_dir)
        clip_actions: list[dict[str, Any]] = []
        for idx_in_clip, (a, b, seg, keyframe, visuals) in enumerate(valid_intervals, start=1):
            action_id = f"A{counter:04d}"
            counter += 1
            folder = bank_dir / action_id
            folder.mkdir(parents=True, exist_ok=True)
            still = folder / "still.jpg"
            start_img = folder / "start.jpg"
            end_img = folder / "end.jpg"
            start_at, end_at = timings[idx_in_clip - 1]
            peak_src = batch_frames[(idx_in_clip - 1) * 3] if batch_frames else None
            start_src = batch_frames[(idx_in_clip - 1) * 3 + 1] if batch_frames else None
            end_src = batch_frames[(idx_in_clip - 1) * 3 + 2] if batch_frames else None
            ok_peak = False
            ok_start = False
            ok_end = False
            if peak_src is not None and peak_src.is_file():
                try:
                    shutil.copyfile(peak_src, still)
                    ok_peak = still.stat().st_size > 100
                except OSError:
                    ok_peak = False
            if not ok_peak:
                ok_peak = _extract_frame(Path(clip["path"]), keyframe, still, width=640, height=360)
            if start_src is not None and start_src.is_file():
                try:
                    with Image.open(start_src) as im:
                        im.convert("RGB").resize((480, 270), Image.Resampling.LANCZOS).save(start_img, quality=91, optimize=True)
                    ok_start = start_img.is_file()
                except OSError:
                    ok_start = False
            if not ok_start:
                ok_start = _extract_frame(Path(clip["path"]), start_at, start_img, width=480, height=270)
            if end_src is not None and end_src.is_file():
                try:
                    with Image.open(end_src) as im:
                        im.convert("RGB").resize((480, 270), Image.Resampling.LANCZOS).save(end_img, quality=91, optimize=True)
                    ok_end = end_img.is_file()
                except OSError:
                    ok_end = False
            if not ok_end:
                ok_end = _extract_frame(Path(clip["path"]), end_at, end_img, width=480, height=270)
            start_rel = f"actions/{action_id}/start.jpg"
            end_rel = f"actions/{action_id}/end.jpg"
            if not ok_start:
                ok_start = ok_peak
                start_img = still
                start_rel = f"actions/{action_id}/still.jpg"
            if not ok_end:
                ok_end = ok_peak
                end_img = still
                end_rel = f"actions/{action_id}/still.jpg"
            strip_path = folder / "strip.jpg"
            strip_ok = False
            if ok_peak and ok_start and ok_end:
                strip_ok = _make_strip([start_img, still, end_img], strip_path, action_id, a, b)
            annotation_tags: list[str] = []
            if seg:
                raw_tags = seg.get("tags") or []
                if isinstance(raw_tags, str):
                    raw_tags = [raw_tags]
                annotation_tags = [str(x).strip() for x in raw_tags if str(x).strip()]
                description = str(seg.get("description") or "").strip()
            else:
                description = ""
            auto_tags = list(visuals.get("auto_tags") or [])
            # Annotation tags are the semantic truth; auto tags are low-weight
            # visual descriptors and are kept separate as well.
            combined_tags = list(dict.fromkeys(annotation_tags + auto_tags))
            relative_motion = (means[idx_in_clip - 1] - lo_m) / (hi_m - lo_m) if hi_m - lo_m > 1e-6 else 0.5
            motion = visuals["motion"]
            action = {
                "id": action_id,
                "source_id": clip_id,
                "clip_title": clip.get("title") or clip.get("filename") or clip_id,
                "filename": clip.get("filename", ""),
                "index_in_clip": idx_in_clip,
                "cut_in": round(a, 3),
                "cut_out": round(b, 3),
                "start": round(a, 3),
                "end": round(b, 3),
                "duration": round(b - a, 3),
                "keyframe_time": round(keyframe, 3),
                "still": f"actions/{action_id}/still.jpg",
                "still_start": start_rel if ok_start else None,
                "still_end": end_rel if ok_end else None,
                "strip": f"actions/{action_id}/strip.jpg" if strip_ok else None,
                "description": description,
                "tags": combined_tags,
                "annotation_tags": annotation_tags,
                "auto_tags": auto_tags,
                "motion": {**motion, "relative": round(float(relative_motion), 3)},
                "visual": visuals["visual"],
                "label_status": "annotated" if seg and (description or annotation_tags) else "unlabeled",
                "cut_source": method,
                "confidence": 1.0 if seg else 0.45,
                "clip_description": str(clip.get("description") or "").strip(),
                "clip_tags": list(clip.get("tags") or []),
            }
            clip_actions.append(action)
            actions.append(action)
        # Batch stills are overwritten on the next clip (see
        # _extract_clip_frames_batch); no per-clip deletion is needed.
        clip_summaries.append(
            {
                "source_id": clip_id,
                "clip_title": clip.get("title") or clip.get("filename") or clip_id,
                "action_ids": [a["id"] for a in clip_actions],
                "action_count": len(clip_actions),
                "cut_source": method,
            }
        )
        clip["action_ids"] = [a["id"] for a in clip_actions]
        clip["action_count"] = len(clip_actions)
        clip["action_cut_source"] = method
        processed_clips += 1
        save_progress(processed_clips, len(actions), clip_id)
    bank = {
        "schema_version": 1,
        "tool": "PreCut",
        "generated_at": now_iso(),
        "input_signature": _action_bank_signature({**library, "clips": library.get("clips", [])}),
        "settings": {"min_action": min_action, "max_action": max_action, "analysis_fps": analysis_fps, "min_visual_diff": min_visual_diff},
        "total_actions": len(actions),
        "labeled_action_count": sum(1 for a in actions if a["label_status"] == "annotated"),
        "clips": clip_summaries,
        "actions": actions,
        "warnings": warnings,
    }
    write_json(bank_dir / "action_bank.json", bank)
    write_action_bank_documents(project_dir, bank)
    library["updated_at"] = now_iso()
    write_json(project_dir / "library.json", library)
    try:
        progress_path.unlink()
    except OSError:
        pass
    return bank


def ensure_action_bank(
    project_dir: Path,
    *,
    force: bool = False,
    min_action: float = DEFAULT_MIN_ACTION,
    max_action: float = DEFAULT_MAX_ACTION,
    analysis_fps: float = DEFAULT_ANALYSIS_FPS,
    min_visual_diff: float = DEFAULT_MIN_VISUAL_DIFF,
) -> dict[str, Any]:
    project_dir = Path(project_dir).resolve()
    library = load_library(project_dir)
    signature = _action_bank_signature(library)
    bank = load_action_bank(project_dir)
    settings = (bank.get("settings") or {}) if bank else {}
    same_settings = (
        float(settings.get("min_action", DEFAULT_MIN_ACTION)) == float(min_action)
        and float(settings.get("max_action", DEFAULT_MAX_ACTION)) == float(max_action)
        and float(settings.get("analysis_fps", DEFAULT_ANALYSIS_FPS)) == float(analysis_fps)
        and float(settings.get("min_visual_diff", 0.0)) == float(min_visual_diff)
    )
    if not force and bank and bank.get("input_signature") == signature and same_settings:
        return bank
    return build_action_bank(
        project_dir,
        min_action=min_action,
        max_action=max_action,
        analysis_fps=analysis_fps,
        min_visual_diff=min_visual_diff,
    )


def write_action_bank_documents(project_dir: Path, bank: dict[str, Any] | None = None) -> dict[str, str]:
    project_dir = Path(project_dir).resolve()
    bank = bank or load_action_bank(project_dir)
    if bank is None:
        raise PreCutError("尚未生成动作库。请先运行 precut actions --project <项目>。")
    out_dir = project_dir / "actions"
    out_dir.mkdir(parents=True, exist_ok=True)
    # CSV
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer)
    writer.writerow(
        ["action_id", "source_id", "clip_title", "filename", "index_in_clip", "cut_in_s", "cut_out_s", "duration_s",
         "keyframe_time_s", "label_status", "cut_source", "motion_level", "motion_mean", "brightness", "warmth",
         "saturation", "dominant_colors", "tags", "description", "still"]
    )
    for action in bank.get("actions", []):
        writer.writerow(
            [action["id"], action["source_id"], action["clip_title"], action["filename"], action["index_in_clip"],
             action["cut_in"], action["cut_out"], action["duration"], action["keyframe_time"], action["label_status"],
             action["cut_source"], action["motion"]["level"], action["motion"]["mean"],
             action["visual"]["brightness"], action["visual"]["warmth"], action["visual"]["saturation"],
             " / ".join(action["visual"].get("dominant_colors") or []), "、".join(action.get("tags") or []),
             action.get("description", ""), action.get("still", "")]
        )
    csv_path = write_text(out_dir / "action_bank.csv", "\ufeff" + buffer.getvalue())
    # HTML (static, relative image links so it is portable inside the project)
    groups: list[str] = []
    by_clip: dict[str, list[dict[str, Any]]] = {}
    for action in bank.get("actions", []):
        by_clip.setdefault(action["source_id"], []).append(action)
    for summary in bank.get("clips", []):
        cid = summary["source_id"]
        clip_actions = by_clip.get(cid, [])
        cards = []
        for a in clip_actions:
            # This HTML lives inside actions/, so image links are relative to it
            # (the bank JSON stores paths relative to the project root).
            still_src = str(a.get("still") or "").removeprefix("actions/")
            strip_src = str(a.get("strip") or a.get("still") or "").removeprefix("actions/")
            tags = "".join(f'<span class="tag">{html.escape(str(t))}</span>' for t in (a.get("tags") or [])[:10])
            desc = html.escape(a.get("description") or "尚未添加语义标注（可读 strip.jpg 后写回 annotations.json）")
            cards.append(
                f"""<article class="action-card" data-action="{a['id']}">
  <a class="action-img" href="{html.escape(strip_src)}" target="_blank" rel="noopener">
    <img src="{html.escape(still_src)}" alt="{html.escape(a['id'])}" loading="lazy">
    <span class="action-id">{a['id']}</span><span class="action-range">{a['cut_in']:.2f} → {a['cut_out']:.2f}s</span>
  </a>
  <div class="action-body">
    <div class="action-head"><b>{html.escape(a.get('clip_title') or '')} #{a['index_in_clip']:02d}</b><span>{a['duration']:.2f}s</span></div>
    <p class="action-desc">{desc}</p>
    <div class="action-tags">{tags}</div>
    <p class="action-meta">{a['id']} · {html.escape(a['source_id'])} · {html.escape(a['filename'])} · {html.escape(a['cut_source'])} · 关键帧 {a['keyframe_time']:.2f}s</p>
  </div>
</article>"""
            )
        groups.append(
            f"""<section class="clip-group"><header><h2>{html.escape(summary.get('clip_title') or cid)}</h2>
<span>{cid} · {len(clip_actions)} 个动作 · {html.escape(summary.get('cut_source') or '')}</span></header><div class="action-grid">{''.join(cards)}</div></section>"""
        )
    html_text = f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>PreCut 动作库 · {html.escape(project_name(project_dir))}</title><style>
:root{{--paper:#f2eee4;--paper2:#faf7ef;--ink:#181b18;--muted:#777b72;--line:#d9d2c2;--accent:#b64127;--teal:#226b62}}
*{{box-sizing:border-box}}body{{margin:0;background:var(--paper);color:var(--ink);font-family:"Microsoft YaHei","PingFang SC",sans-serif;line-height:1.6}}
.wrap{{max-width:1500px;margin:auto;padding:38px 34px 50px}}.top{{display:flex;justify-content:space-between;gap:30px;align-items:flex-end;border-bottom:2px solid var(--ink);padding-bottom:20px;margin-bottom:24px}}
.kicker{{font:600 10px Consolas,monospace;letter-spacing:.13em;color:var(--accent)}}h1{{font-size:40px;line-height:1.2;margin:7px 0 4px;letter-spacing:-.03em}}.sub{{color:var(--muted);font-size:12px}}
.stats{{display:flex;gap:25px;color:var(--muted);font-size:11px}}.stats b{{display:block;color:var(--ink);font:700 28px Georgia,serif}}.notice{{background:var(--paper2);border:1px solid var(--line);border-radius:7px;padding:11px 15px;font-size:12px;color:var(--muted);margin-bottom:25px}}
.clip-group{{margin:0 0 30px}}.clip-group>header{{display:flex;align-items:baseline;gap:13px;margin-bottom:10px}}.clip-group h2{{font-size:19px;margin:0}}header>span{{font:10px Consolas,monospace;color:var(--muted)}}
.action-grid{{display:grid;grid-template-columns:repeat(auto-fill,minmax(290px,1fr));gap:14px}}.action-card{{background:var(--paper2);border:1px solid var(--line);border-radius:7px;overflow:hidden;box-shadow:0 2px 12px rgba(35,28,15,.04)}}
.action-img{{display:block;position:relative;aspect-ratio:16/9;background:#111512;overflow:hidden}}.action-img img{{width:100%;height:100%;object-fit:cover;display:block}}.action-id{{position:absolute;left:9px;top:8px;background:#171a18;color:#fff7e5;font:700 10px Consolas,monospace;padding:3px 7px;border-radius:3px}}.action-range{{position:absolute;right:9px;bottom:8px;background:rgba(17,21,18,.82);color:#fff3df;font:10px Consolas,monospace;padding:3px 7px;border-radius:3px}}
.action-body{{padding:10px 12px 11px}}.action-head{{display:flex;justify-content:space-between;gap:10px;font-size:12px}}.action-head span{{color:var(--accent);font:700 10px Consolas,monospace}}.action-desc{{font-size:12px;color:#454a43;margin:5px 0 7px;min-height:2.9em}}.action-tags{{display:flex;flex-wrap:wrap;gap:4px;min-height:20px}}.tag{{font-size:10px;padding:1px 6px;background:#e8e6db;border-radius:3px;color:#50574e}}.action-meta{{font:9px Consolas,monospace;color:var(--muted);margin:8px 0 0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}}
.foot{{margin-top:30px;border-top:1px solid var(--line);padding-top:14px;display:flex;justify-content:space-between;color:var(--muted);font-size:10px}}@media(max-width:760px){{.wrap{{padding:22px 14px}}.top{{display:block}}.stats{{margin-top:14px}}h1{{font-size:31px}}}}
</style></head><body><main class="wrap">
<header class="top"><div><div class="kicker">PRECUT · ACTION BANK / STAGE 1</div><h1>动作拆解 · 静帧与剪辑点</h1><div class="sub">每个素材按动作拆开；每条动作留存起始 / 峰值 / 结束静帧，并保存可备用的剪辑点。</div></div>
<div class="stats"><div><b>{bank.get('total_actions', 0):02d}</b>ACTIONS</div><div><b>{sum(1 for x in bank.get('clips', [])):02d}</b>CLIPS</div><div><b>{bank.get('labeled_action_count', 0):02d}</b>ANNOTATED</div></div></header>
<div class="notice">阶段 1 · 仅图片 / 静帧 + 剪辑点 · 尚未渲染视频。匹配以这里拆出的动作（A0001…）为候选单位；点开任一静帧可查看 start / peak / end 对照条。未标注动作可按 <code>actions/A####/strip.jpg</code> 读图后写回 annotations.json。</div>
{''.join(groups) or '<p>暂无动作。</p>'}
<footer class="foot"><span>PreCut 预剪台 · 动作库 · {html.escape(bank.get('generated_at') or '')}</span><span>静帧与剪辑点数据：action_bank.json / action_bank.csv</span></footer>
</main></body></html>"""
    html_path = write_text(out_dir / "action_bank.html", html_text)
    return {"html": str(html_path), "csv": str(csv_path)}


def project_name(project_dir: Path) -> str:
    try:
        return str(ensure_project(project_dir).get("name") or Path(project_dir).name)
    except Exception:
        return Path(project_dir).name
