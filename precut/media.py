from __future__ import annotations

import math
import os
import re
import shutil
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from .util import (
    PreCutError,
    ensure_project,
    ffprobe_json,
    find_ffmpeg,
    finite_number,
    load_library,
    now_iso,
    parse_fraction,
    read_json,
    run_process,
    write_json,
)


VIDEO_EXTENSIONS = {
    ".mp4",
    ".mov",
    ".mkv",
    ".m4v",
    ".avi",
    ".webm",
    ".mts",
    ".m2ts",
    ".3gp",
    ".mpg",
    ".mpeg",
    ".wmv",
    ".ts",
    ".ogv",
}

DEFAULT_SETTINGS: dict[str, Any] = {
    "width": 1920,
    "height": 1080,
    "fps": 30,
    "video_bitrate_kbps": 8000,
    "audio_bitrate_kbps": 192,
    "audio_sample_rate": 48000,
    "keep_audio": True,
    "video_codec": "h264",
    "pixel_format": "yuv420p",
    "video_preset": "medium",
}


def _hidden_or_junk(name: str) -> bool:
    return name.startswith(".") or name.lower() in {"system volume information", "$recycle.bin", "__macosx"}


def discover_media(source_dir: Path, *, recursive: bool = True, exclude: Path | None = None) -> list[Path]:
    source_dir = Path(source_dir).expanduser().resolve()
    if not source_dir.is_dir():
        raise PreCutError(f"素材文件夹不存在：{source_dir}")
    excluded = Path(exclude).resolve() if exclude else None
    found: list[Path] = []
    if recursive:
        for current, dirs, files in os.walk(source_dir):
            current_path = Path(current)
            if excluded and current_path.resolve() == excluded:
                dirs[:] = []
                continue
            dirs[:] = sorted(
                [d for d in dirs if not _hidden_or_junk(d) and not (excluded and (current_path / d).resolve() == excluded)],
                key=str.casefold,
            )
            for name in sorted(files, key=str.casefold):
                if not _hidden_or_junk(name) and Path(name).suffix.lower() in VIDEO_EXTENSIONS:
                    found.append((current_path / name).resolve())
    else:
        for item in sorted(source_dir.iterdir(), key=lambda p: p.name.casefold()):
            if item.is_file() and not _hidden_or_junk(item.name) and item.suffix.lower() in VIDEO_EXTENSIONS:
                found.append(item.resolve())
    return found


def aspect_label(width: int, height: int) -> str:
    g = math.gcd(int(width), int(height)) or 1
    w, h = int(width) // g, int(height) // g
    known = {(16, 9): "16:9", (9, 16): "9:16", (1, 1): "1:1", (4, 5): "4:5", (3, 4): "3:4", (4, 3): "4:3", (21, 9): "21:9"}
    if (w, h) in known:
        return known[(w, h)]
    return f"{w}:{h}"


def validate_settings(settings: dict[str, Any]) -> dict[str, Any]:
    out = dict(DEFAULT_SETTINGS)
    out.update(settings or {})
    try:
        width = int(out["width"])
        height = int(out["height"])
        fps = int(out["fps"])
        bitrate = int(out["video_bitrate_kbps"])
        audio_bitrate = int(out["audio_bitrate_kbps"])
        sample_rate = int(out["audio_sample_rate"])
    except (TypeError, ValueError) as exc:
        raise PreCutError("项目输出参数必须是数字：width / height / fps / bitrate。") from exc
    if width <= 0 or height <= 0 or width % 2 or height % 2 or width < 160 or height < 160:
        raise PreCutError("输出宽高必须是 ≥160 的偶数；请检查 width / height。")
    if width > 7680 or height > 7680:
        raise PreCutError("输出宽高过大（最大 7680）。")
    if not 1 <= fps <= 120:
        raise PreCutError("fps 须在 1–120 之间。")
    if not 100 <= bitrate <= 200000:
        raise PreCutError("video_bitrate_kbps 须在 100–200000 之间。")
    if not 32 <= audio_bitrate <= 512:
        raise PreCutError("audio_bitrate_kbps 须在 32–512 之间。")
    if sample_rate not in (44100, 48000):
        raise PreCutError("audio_sample_rate 目前支持 44100 或 48000。")
    out.update(
        {
            "width": width,
            "height": height,
            "fps": fps,
            "video_bitrate_kbps": bitrate,
            "audio_bitrate_kbps": audio_bitrate,
            "audio_sample_rate": sample_rate,
            "keep_audio": bool(out.get("keep_audio", True)),
            "video_codec": str(out.get("video_codec") or "h264"),
            "pixel_format": str(out.get("pixel_format") or "yuv420p"),
            "video_preset": str(out.get("video_preset") or "medium"),
            "aspect_ratio": aspect_label(width, height),
        }
    )
    if out["video_codec"] not in {"h264"}:
        raise PreCutError("目前仅实现了 H.264 成片链路；video_codec 请设为 h264。")
    if out["pixel_format"] != "yuv420p":
        raise PreCutError("目前仅实现了 yuv420p 成片；pixel_format 请设为 yuv420p。")
    if out["video_preset"] not in {"ultrafast", "superfast", "veryfast", "faster", "fast", "medium", "slow", "slower"}:
        raise PreCutError("无效的 x264 preset。")
    return out


def preview_dimensions(settings: dict[str, Any], max_side: int = 960) -> tuple[int, int]:
    width, height = int(settings["width"]), int(settings["height"])
    scale = min(1.0, max_side / max(width, height))
    pw = max(2, int(round(width * scale / 2) * 2))
    ph = max(2, int(round(height * scale / 2) * 2))
    return pw, ph


def probe_video(path: Path) -> dict[str, Any]:
    path = Path(path).resolve()
    data = ffprobe_json(path)
    streams = data.get("streams", []) or []
    fmt = data.get("format", {}) or {}
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    if video is None:
        raise PreCutError(f"文件没有可读视频流：{path}")
    audios = [s for s in streams if s.get("codec_type") == "audio"]
    raw_width = int(video.get("width") or 0)
    raw_height = int(video.get("height") or 0)
    rotation: int | float = 0
    for side in video.get("side_data_list", []) or []:
        if isinstance(side, dict) and "rotation" in side:
            rotation = side["rotation"]
            break
    if not rotation:
        rotation = (video.get("tags") or {}).get("rotate", 0)
    try:
        rotation = int(float(rotation)) % 360
    except (TypeError, ValueError):
        rotation = 0
    display_width, display_height = (raw_height, raw_width) if rotation in (90, 270) else (raw_width, raw_height)
    try:
        duration = float(fmt.get("duration") or video.get("duration") or 0)
    except (TypeError, ValueError):
        duration = 0.0
    if duration <= 0:
        raise PreCutError(f"无法读取时长：{path}")
    fps = parse_fraction(video.get("avg_frame_rate")) or parse_fraction(video.get("r_frame_rate"))
    try:
        size = int(fmt.get("size") or path.stat().st_size)
    except (TypeError, ValueError):
        size = path.stat().st_size
    return {
        "duration": round(duration, 6),
        "size_bytes": size,
        "format_name": fmt.get("format_name", ""),
        "bit_rate": int(float(fmt.get("bit_rate") or 0)),
        "width": raw_width,
        "height": raw_height,
        "display_width": display_width,
        "display_height": display_height,
        "rotation": rotation,
        "aspect_ratio": aspect_label(display_width, display_height),
        "fps": round(fps, 6) if fps else None,
        "video_codec": video.get("codec_name", ""),
        "pix_fmt": video.get("pix_fmt", ""),
        "has_audio": bool(audios),
        "audio_streams": [
            {
                "codec": a.get("codec_name", ""),
                "sample_rate": a.get("sample_rate", ""),
                "channels": a.get("channels"),
            }
            for a in audios
        ],
    }


def _font(size: int, bold: bool = False) -> ImageFont.ImageFont:
    names = ["msyhbd.ttc" if bold else "msyh.ttc", "segoeuib.ttf" if bold else "segoeui.ttf", "arialbd.ttf" if bold else "arial.ttf"]
    for name in names:
        for base in (r"C:\Windows\Fonts", "/usr/share/fonts/truetype/dejavu", "/usr/share/fonts/truetype/liberation", "/System/Library/Fonts/Supplemental"):
            try:
                return ImageFont.truetype(str(Path(base) / name), size)
            except OSError:
                pass
    return ImageFont.load_default()


def _extract_frame(path: Path, at: float, out_path: Path, *, width: int = 480, height: int = 270) -> bool:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    vf = (
        f"scale={width}:{height}:force_original_aspect_ratio=decrease:flags=lanczos,"
        f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=0x121513"
    )
    try:
        run_process(
            [
                find_ffmpeg(),
                "-v",
                "error",
                "-nostdin",
                "-y",
                "-ss",
                f"{max(0.0, at):.4f}",
                "-i",
                str(path),
                "-frames:v",
                "1",
                "-vf",
                vf,
                "-q:v",
                "3",
                str(out_path),
            ]
        )
        return out_path.is_file() and out_path.stat().st_size > 100
    except PreCutError:
        return False


def _make_artifacts(project_dir: Path, clip: dict[str, Any]) -> list[str]:
    """Create a cover thumb and a six-frame contact sheet for a library clip."""
    warnings: list[str] = []
    path = Path(clip["path"])
    clip_dir = project_dir / "materials" / clip["id"]
    clip_dir.mkdir(parents=True, exist_ok=True)
    duration = float(clip["duration"])
    fractions = [0.04, 0.2, 0.36, 0.52, 0.68, 0.84]
    times = [round(min(duration - 0.04, max(0.0, duration * f)), 3) for f in fractions]
    frames: list[Path] = []
    for i, t in enumerate(times):
        frame = clip_dir / f"frame_{i:02d}.jpg"
        if _extract_frame(path, t, frame, width=360, height=224):
            frames.append(frame)
        else:
            warnings.append(f"{clip['id']} 抽取第 {i + 1} 帧失败（{t:.2f}s）")
    thumb = clip_dir / "thumb.jpg"
    if not _extract_frame(path, min(max(0.0, duration * 0.36), max(0.0, duration - 0.05)), thumb, width=480, height=270):
        warnings.append(f"{clip['id']} 生成缩略图失败")
    # A simple six-cell strip. Cards with fewer than six frames still render.
    cols, rows = 3, 2
    cell_w, cell_h = 360, 224
    gap, header, label = 8, 42, 28
    sheet_w = gap + cols * (cell_w + gap)
    sheet_h = header + rows * (cell_h + label + gap) + gap
    image = Image.new("RGB", (sheet_w, sheet_h), "#121513")
    draw = ImageDraw.Draw(image)
    title_font = _font(17, True)
    small = _font(14)
    draw.text((gap + 3, 11), f"{clip['id']} / {clip['filename']}", font=title_font, fill="#f4f0e7")
    info = f"{clip['duration']:.2f}s  ·  {clip.get('display_width')}×{clip.get('display_height')}  ·  接触表"
    bbox = draw.textbbox((0, 0), info, font=small)
    draw.text((sheet_w - gap - 3 - (bbox[2] - bbox[0]), 15), info, font=small, fill="#9a9b91")
    for i, frame in enumerate(frames):
        row, col = divmod(i, cols)
        x = gap + col * (cell_w + gap)
        y = header + row * (cell_h + label + gap)
        with Image.open(frame) as picture:
            image.paste(picture.convert("RGB"), (x, y))
        draw.rectangle((x, y + cell_h, x + cell_w, y + cell_h + label), fill="#1c201d")
        draw.text((x + 8, y + cell_h + 5), f"{times[i]:05.2f}s", font=small, fill="#f0a08d")
    sheet = clip_dir / "sheet_01.jpg"
    image.save(sheet, format="JPEG", quality=88, optimize=True)
    clip["thumb"] = f"materials/{clip['id']}/thumb.jpg"
    clip["contact_sheet"] = f"materials/{clip['id']}/sheet_01.jpg"
    clip["contact_frames"] = [round(t, 3) for t in times]
    return warnings


def _derive_tags(filename: str) -> list[str]:
    stem = Path(filename).stem
    tokens = [t.strip().lower() for t in re.split(r"[\s_\-.]+", stem) if len(t.strip()) >= 2]
    tokens = [t for t in tokens if not t.isdigit()]
    # Prefer the whole name when the filenames are Chinese phrases.
    result: list[str] = []
    chinese = "".join(re.findall(r"[\u4e00-\u9fff]+", stem))
    if chinese and chinese not in tokens:
        # Split common delimiters already done above; adding the full stem
        # gives search something to work with even for plain filenames.
        tokens.append(chinese.lower())
    for token in tokens:
        if token and token not in result:
            result.append(token)
    return result[:12]


def _default_title(filename: str) -> str:
    stem = Path(filename).stem
    cleaned = re.sub(r"[_\-]+", " ", stem).strip()
    return cleaned or filename


def init_project(
    project_dir: Path,
    *,
    source_dir: Path | None = None,
    name: str | None = None,
    settings: dict[str, Any] | None = None,
    recursive: bool = True,
) -> dict[str, Any]:
    project_dir = Path(project_dir).expanduser().resolve()
    if (project_dir / "project.json").exists():
        raise PreCutError(f"项目已存在：{project_dir / 'project.json'}。换一个 --project 路径，或继续使用 scan / script 命令。")
    project_dir.mkdir(parents=True, exist_ok=True)
    for sub in ("materials", "review/thumbs", "storyboard", "final", "logs", "logs/history", ".tmp", "downloads"):
        (project_dir / sub).mkdir(parents=True, exist_ok=True)
    validated = validate_settings(settings or {})
    source_path = Path(source_dir).expanduser().resolve() if source_dir else None
    project = {
        "schema_version": 1,
        "tool": "PreCut",
        "version": "1.2.1",
        "name": name or (source_path.name if source_path else "PreCut 项目"),
        "created_at": now_iso(),
        "updated_at": now_iso(),
        "source_dirs": [str(source_path)] if source_path else [],
        "recursive": recursive,
        "settings": validated,
        "revision": 0,
    }
    write_json(project_dir / "project.json", project)
    write_json(project_dir / "library.json", {"schema_version": 1, "updated_at": now_iso(), "clips": [], "scan_errors": []})
    if source_path:
        scan_source(project_dir, source_path, recursive=recursive)
    return ensure_project(project_dir)


def scan_source(
    project_dir: Path,
    source_dir: Path,
    *,
    recursive: bool | None = None,
    progress_path: Path | None = None,
) -> dict[str, Any]:
    project_dir = Path(project_dir).expanduser().resolve()
    project = ensure_project(project_dir)
    source_path = Path(source_dir).expanduser().resolve()
    if not source_path.is_dir():
        raise PreCutError(f"素材文件夹不存在：{source_path}")
    recursive = bool(project.get("recursive", True)) if recursive is None else recursive
    library = load_library(project_dir)
    existing_by_path = {str(Path(c["path"]).resolve()): c for c in library.get("clips", []) if c.get("path")}
    max_id = 0
    for c in library.get("clips", []):
        match = re.fullmatch(r"M(\d+)", c.get("id", ""))
        if match:
            max_id = max(max_id, int(match.group(1)))
    paths = discover_media(source_path, recursive=recursive, exclude=project_dir)
    scanned = 0

    def report_progress() -> None:
        if progress_path is None:
            return
        try:
            write_json(
                progress_path,
                {
                    "status": "building", "step": "scanning", "updated_at": now_iso(),
                    "clips_total": len(paths), "clips_done": scanned,
                },
            )
        except OSError:
            pass

    report_progress()
    errors = list(library.get("scan_errors", []))
    added: list[dict[str, Any]] = []
    updated: list[dict[str, Any]] = []
    for path in paths:
        key = str(path.resolve())
        if key in existing_by_path:
            clip = existing_by_path[key]
            if not Path(clip.get("thumb", "")).is_absolute():
                thumb = project_dir / clip.get("thumb", "")
                if clip.get("thumb") and not thumb.is_file():
                    warnings = _make_artifacts(project_dir, clip)
                    for warning in warnings:
                        errors.append({"file": clip["filename"], "error": warning})
                    updated.append(clip)
                elif not clip.get("thumb"):
                    warnings = _make_artifacts(project_dir, clip)
                    for warning in warnings:
                        errors.append({"file": clip["filename"], "error": warning})
                    updated.append(clip)
            scanned += 1
            report_progress()
            continue
        max_id += 1
        clip_id = f"M{max_id:03d}"
        try:
            info = probe_video(path)
        except PreCutError as exc:
            errors.append({"file": str(path), "error": str(exc)})
            scanned += 1
            report_progress()
            continue
        clip = {
            "id": clip_id,
            "title": _default_title(path.name),
            "filename": path.name,
            "path": str(path),
            "relative_path": os.path.relpath(path, source_path).replace("\\", "/"),
            "source": "local",
            "source_dir": str(source_path),
            "imported_at": now_iso(),
            **info,
            "tags": _derive_tags(path.name),
            "description": "",
            "annotation_status": "filename_only",
            "license": {"type": "user_supplied", "note": "用户指定文件夹内的本地素材；版权与隐私由用户确认。"},
            "origin_url": None,
            "contact_frames": [],
            "segments": [],
        }
        warnings = _make_artifacts(project_dir, clip)
        for warning in warnings:
            errors.append({"file": path.name, "error": warning})
        clip["segments"] = [
            {
                "id": f"{clip_id}-S01",
                "start": 0.0,
                "end": round(float(info["duration"]), 3),
                "description": clip["description"],
                "tags": list(clip["tags"]),
                "auto": True,
            }
        ]
        library.setdefault("clips", []).append(clip)
        existing_by_path[key] = clip
        added.append(clip)
        scanned += 1
        report_progress()
    if str(source_path) not in project.get("source_dirs", []):
        project.setdefault("source_dirs", []).append(str(source_path))
    project["updated_at"] = now_iso()
    library["updated_at"] = now_iso()
    library["scan_errors"] = errors[-80:]
    write_json(project_dir / "project.json", project)
    write_json(project_dir / "library.json", library)
    return {"added": added, "updated": updated, "errors": errors, "library": library, "project": project}


def import_video_file(
    project_dir: Path,
    path: Path,
    *,
    title: str | None = None,
    description: str = "",
    tags: list[str] | None = None,
    source: str = "url",
    origin_url: str | None = None,
    license_info: dict[str, Any] | None = None,
    imported_metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Import one externally downloaded file into the project library."""
    project_dir = Path(project_dir).resolve()
    project = ensure_project(project_dir)
    library = load_library(project_dir)
    path = Path(path).resolve()
    same = next((c for c in library.get("clips", []) if c.get("origin_url") and origin_url and c.get("origin_url") == origin_url), None)
    if same:
        return same
    max_id = 0
    for c in library.get("clips", []):
        match = re.fullmatch(r"M(\d+)", c.get("id", ""))
        if match:
            max_id = max(max_id, int(match.group(1)))
    info = probe_video(path)
    clip_id = f"M{max_id + 1:03d}"
    clip = {
        "id": clip_id,
        "title": title or _default_title(path.name),
        "filename": path.name,
        "path": str(path),
        "relative_path": os.path.relpath(path, project_dir).replace("\\", "/"),
        "source": source,
        "source_dir": str(project_dir / "downloads"),
        "imported_at": now_iso(),
        **info,
        "tags": list(dict.fromkeys(tags or _derive_tags(path.name))),
        "description": description or "",
        "annotation_status": "online_metadata" if description else "filename_only",
        "license": license_info or {"type": "unknown", "note": "来源元数据未提供许可信息，使用前请核实。"},
        "origin_url": origin_url,
        "imported_metadata": imported_metadata or {},
        "contact_frames": [],
        "segments": [],
    }
    _make_artifacts(project_dir, clip)
    clip["segments"] = [
        {
            "id": f"{clip_id}-S01",
            "start": 0.0,
            "end": round(float(info["duration"]), 3),
            "description": clip["description"],
            "tags": list(clip["tags"]),
            "auto": True,
        }
    ]
    library.setdefault("clips", []).append(clip)
    library["updated_at"] = now_iso()
    write_json(project_dir / "library.json", library)
    project["updated_at"] = now_iso()
    write_json(project_dir / "project.json", project)
    return clip


def _tag_list(value: Any, label: str) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        value = re.split(r"[,，、;；\n]+", value)
    if not isinstance(value, list):
        raise PreCutError(f"{label} 必须是字符串列表。")
    seen: set[str] = set()
    result: list[str] = []
    for item in value:
        text = str(item).strip()
        if text and text.casefold() not in seen:
            seen.add(text.casefold())
            result.append(text)
    return result


def annotate_library(project_dir: Path, annotations: Any) -> dict[str, Any]:
    """Merge retrieved/visual metadata into the searchable library.

    Preferred shape: {"clips":[{"filename"|"id"|"clip_id":..., "title":..., "tags":[...],
                                "description":..., "segments":[{start,end,description,tags}]}]}
    """
    project_dir = Path(project_dir).resolve()
    ensure_project(project_dir)
    library = load_library(project_dir)
    entries = annotations.get("clips") if isinstance(annotations, dict) else annotations
    if not isinstance(entries, list):
        raise PreCutError("标注文件应为 {\"clips\": [...]} 或 clips 列表。")
    clips = library.get("clips", [])
    by_id = {c["id"]: c for c in clips}
    by_filename = {c["filename"]: c for c in clips}
    by_path = {str(Path(c["path"]).resolve()): c for c in clips if c.get("path")}
    changed: list[dict[str, Any]] = []
    for number, raw in enumerate(entries, start=1):
        if not isinstance(raw, dict):
            raise PreCutError(f"标注第 {number} 项必须是对象。")
        clip = None
        if raw.get("id") or raw.get("clip_id"):
            clip = by_id.get(str(raw.get("id") or raw.get("clip_id")))
        if clip is None and raw.get("filename"):
            name = str(raw["filename"])
            clip = by_filename.get(name) or by_path.get(str(Path(name).resolve()))
        if clip is None and raw.get("path"):
            clip = by_path.get(str(Path(str(raw["path"])).resolve()))
        if clip is None:
            raise PreCutError(f"标注第 {number} 项找不到对应素材（{raw.get('id') or raw.get('filename') or raw.get('path')}）。")
        if "title" in raw and str(raw["title"]).strip():
            clip["title"] = str(raw["title"]).strip()[:120]
        if "description" in raw:
            clip["description"] = str(raw["description"] or "").strip()[:2000]
        if "tags" in raw:
            clip["tags"] = _tag_list(raw.get("tags"), f"第 {number} 项 tags")[:30]
        raw_segments = raw.get("segments")
        if raw_segments is not None:
            if not isinstance(raw_segments, list):
                raise PreCutError(f"标注 {clip['id']} 的 segments 必须是列表。")
            segments: list[dict[str, Any]] = []
            previous_end = 0.0
            duration = float(clip["duration"])
            for s_index, seg in enumerate(raw_segments, start=1):
                if not isinstance(seg, dict):
                    raise PreCutError(f"标注 {clip['id']} 第 {s_index} 段必须是对象。")
                try:
                    start = finite_number(seg.get("start"), f"{clip['id']} segments[{s_index}].start")
                    end = finite_number(seg.get("end"), f"{clip['id']} segments[{s_index}].end")
                except PreCutError as exc:
                    raise exc
                if start < 0 or end <= start or end > duration + 0.05:
                    raise PreCutError(f"标注 {clip['id']} 第 {s_index} 段时间无效：{start}–{end}（素材 {duration:.2f}s）。")
                end = min(end, duration)
                if start < previous_end - 0.001:
                    raise PreCutError(f"标注 {clip['id']} 第 {s_index} 段与其他段重叠：{start}–{end}。")
                previous_end = end
                text = str(seg.get("description") or clip.get("description") or "").strip()
                tags = _tag_list(seg.get("tags"), f"{clip['id']} segments[{s_index}].tags")
                if not tags:
                    tags = list(clip.get("tags", []))
                if not text and not tags:
                    raise PreCutError(f"标注 {clip['id']} 第 {s_index} 段需要 description 或 tags。")
                segments.append(
                    {
                        "id": f"{clip['id']}-S{s_index:02d}",
                        "start": round(start, 3),
                        "end": round(end, 3),
                        "description": text[:2000],
                        "tags": tags[:30],
                        "auto": False,
                    }
                )
            if not segments:
                raise PreCutError(f"标注 {clip['id']} 的 segments 不能为空。")
            clip["segments"] = segments
            if not raw.get("tags"):
                merged: list[str] = []
                for seg in segments:
                    for tag in seg.get("tags", []):
                        if tag.casefold() not in {t.casefold() for t in merged}:
                            merged.append(tag)
                if merged:
                    clip["tags"] = merged[:30]
        elif not clip.get("segments"):
            clip["segments"] = [
                {
                    "id": f"{clip['id']}-S01",
                    "start": 0.0,
                    "end": round(float(clip["duration"]), 3),
                    "description": clip.get("description", ""),
                    "tags": list(clip.get("tags", [])),
                    "auto": True,
                }
            ]
        clip["annotation_status"] = "annotated"
        clip["annotated_at"] = now_iso()
        changed.append({"id": clip["id"], "title": clip["title"], "segments": len(clip.get("segments", []))})
    library["updated_at"] = now_iso()
    library["annotation_count"] = sum(1 for c in clips if c.get("annotation_status") == "annotated")
    write_json(project_dir / "library.json", library)
    return {"changed": changed, "library": library}


def library_for_ui(project_dir: Path, library: dict[str, Any]) -> list[dict[str, Any]]:
    clips: list[dict[str, Any]] = []
    for clip in library.get("clips", []):
        item = {k: v for k, v in clip.items() if k not in {"audio_streams", "imported_metadata"}}
        item["thumb_url"] = f"/media/thumb/{clip['id']}"
        item["sheet_url"] = f"/media/sheet/{clip['id']}"
        clips.append(item)
    return clips
