from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any

from PIL import Image as PILImage

from .media import preview_dimensions, validate_settings
from .review import stage1_approval_state
from .util import (
    PreCutError,
    ensure_project,
    ffprobe_json,
    find_ffmpeg,
    load_library,
    parse_fraction,
    read_json,
    run_process,
    sha256_file,
    timecode,
    write_json,
    write_text,
)


def _n(value: float) -> str:
    return f"{float(value):.6f}".rstrip("0").rstrip(".") or "0"


def _clip_map(library: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {clip["id"]: clip for clip in library.get("clips", [])}


def build_filtergraph(
    storyboard: dict[str, Any],
    library: dict[str, Any],
    *,
    width: int,
    height: int,
    fps: int,
    keep_audio: bool | None = None,
) -> tuple[str, list[Path]]:
    clips = _clip_map(library)
    shots = storyboard.get("shots", [])
    if not shots:
        raise PreCutError("分镜为空，无法渲染。")
    if keep_audio is None:
        keep_audio = bool((storyboard.get("settings") or {}).get("keep_audio", True))
    source_order: list[str] = []
    for shot in shots:
        sid = shot.get("source_id")
        if sid not in clips:
            raise PreCutError(f"镜头 {shot.get('id')} 引用的素材不存在：{sid}")
        if sid not in source_order:
            source_order.append(sid)
    inputs: list[Path] = []
    for sid in source_order:
        path = Path(clips[sid].get("path", ""))
        if not path.is_file():
            raise PreCutError(f"时间线引用的素材文件已不存在：{path}")
        inputs.append(path)
    input_index = {sid: i for i, sid in enumerate(source_order)}
    chains: list[str] = []
    concat_labels: list[str] = []
    for i, shot in enumerate(shots):
        clip = clips[shot["source_id"]]
        k = input_index[shot["source_id"]]
        src_in, src_out = float(shot["source_in"]), float(shot["source_out"])
        speed = float(shot.get("speed", 1.0))
        target_dur = float(shot.get("duration", (src_out - src_in) / speed))
        framing = shot.get("framing") or {}
        mode = framing.get("mode", "crop")
        fx = min(1.0, max(0.0, float(framing.get("focus_x", 0.5))))
        fy = min(1.0, max(0.0, float(framing.get("focus_y", 0.5))))
        common = (
            f"[{k}:v:0]trim=start={_n(src_in)}:end={_n(src_out)},"
            f"setpts=(PTS-STARTPTS)/{_n(speed)},fps={int(fps)}"
        )
        if mode == "blur_pad":
            blur = max(8, min(width, height) // 28)
            chains.append(f"{common},split=2[v{i}raw_bg][v{i}raw_fg]")
            chains.append(
                f"[v{i}raw_bg]scale={width}:{height}:force_original_aspect_ratio=increase:flags=bilinear,"
                f"crop={width}:{height},boxblur={blur}:2,eq=brightness=-0.08[bg{i}]"
            )
            chains.append(
                f"[v{i}raw_fg]scale={width}:{height}:force_original_aspect_ratio=decrease:flags=lanczos[fg{i}]"
            )
            chains.append(f"[bg{i}][fg{i}]overlay=(W-w)/2:(H-h)/2:shortest=0,setsar=1,format=yuv420p[v{i}]")
        else:
            chains.append(
                f"{common},scale={width}:{height}:force_original_aspect_ratio=increase:flags=lanczos,"
                f"crop={width}:{height}:(iw-{width})*{fx:.5f}:(ih-{height})*{fy:.5f},"
                f"setsar=1,format=yuv420p[v{i}]"
            )
        shot_audio = bool(shot.get("audio", True)) and keep_audio and bool(clip.get("has_audio"))
        if shot_audio:
            chains.append(
                f"[{k}:a:0]atrim=start={_n(src_in)}:end={_n(src_out)},asetpts=PTS-STARTPTS,"
                f"atempo={_n(speed)},aresample=48000,"
                f"aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=stereo,"
                f"apad,atrim=duration={_n(target_dur)},asetpts=PTS-STARTPTS[a{i}]"
            )
        else:
            chains.append(f"anullsrc=r=48000:cl=stereo,atrim=duration={_n(target_dur)},asetpts=PTS-STARTPTS[a{i}]")
        concat_labels.extend([f"[v{i}]", f"[a{i}]"])
    chains.append("".join(concat_labels) + f"concat=n={len(shots)}:v=1:a=1[vout][aout]")
    return ";\n".join(chains) + "\n", inputs


def _render(
    storyboard: dict[str, Any],
    library: dict[str, Any],
    *,
    width: int,
    height: int,
    fps: int,
    out_path: Path,
    log_path: Path,
    filter_path: Path,
    final: bool,
    settings: dict[str, Any],
) -> dict[str, Any]:
    graph, inputs = build_filtergraph(
        storyboard,
        library,
        width=width,
        height=height,
        fps=fps,
        keep_audio=bool(settings.get("keep_audio", True)),
    )
    write_text(filter_path, graph)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = out_path.with_name(f".{out_path.stem}.rendering.mp4")
    command: list[str | Path] = [find_ffmpeg(), "-hide_banner", "-nostdin", "-y", "-nostats", "-loglevel", "info"]
    for path in inputs:
        command += ["-i", path]
    total = float(storyboard["summary"]["total_duration"])
    command += ["-filter_complex", graph, "-map", "[vout]", "-map", "[aout]", "-t", f"{total:.6f}"]
    if final:
        bitrate = int(settings["video_bitrate_kbps"])
        keyint = max(1, int(fps) * 2)
        command += [
            "-c:v",
            "libx264",
            "-preset",
            str(settings.get("video_preset", "medium")),
            "-profile:v",
            "high",
            "-pix_fmt",
            "yuv420p",
            "-b:v",
            f"{bitrate}k",
            "-minrate",
            f"{bitrate}k",
            "-maxrate",
            f"{bitrate}k",
            "-bufsize",
            f"{bitrate * 2}k",
            "-x264-params",
            f"nal-hrd=cbr:force-cfr=1:keyint={keyint}:min-keyint={max(1, keyint // 2)}",
            "-r",
            str(int(fps)),
            "-fps_mode",
            "cfr",
            "-c:a",
            "aac",
            "-b:a",
            f"{int(settings['audio_bitrate_kbps'])}k",
            "-ar",
            str(int(settings["audio_sample_rate"])),
            "-ac",
            "2",
            "-movflags",
            "+faststart",
            "-map_metadata",
            "-1",
            "-metadata",
            f"title={storyboard.get('title', 'PreCut')}",
            "-metadata",
            "comment=Edited with PreCut after user confirmation",
            "-video_track_timescale",
            str(int(fps) * 1000),
        ]
    else:
        command += [
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "24",
            "-pix_fmt",
            "yuv420p",
            "-r",
            str(int(fps)),
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-ar",
            "48000",
            "-ac",
            "2",
            "-movflags",
            "+faststart",
            "-metadata",
            f"title={storyboard.get('title', 'PreCut')} · 阶段 2 动态预演",
            "-metadata",
            "comment=PreCut animatic preview - not the confirmed final render",
        ]
    command += ["-f", "mp4", temp_path]
    started = time.perf_counter()
    try:
        run_process(command, log_path=log_path)
        if not temp_path.is_file() or temp_path.stat().st_size < 1024:
            raise PreCutError("FFmpeg 没有生成有效输出；请查看渲染日志。")
        os.replace(temp_path, out_path)
    finally:
        if temp_path.exists():
            try:
                temp_path.unlink()
            except OSError:
                pass
    return {
        "path": str(out_path),
        "width": width,
        "height": height,
        "fps": fps,
        "bytes": out_path.stat().st_size,
        "sha256": sha256_file(out_path),
        "render_seconds": round(time.perf_counter() - started, 2),
        "log": str(log_path),
    }


def _extract_poster(preview_path: Path, out_path: Path, width: int = 960) -> bool:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        run_process(
            [
                find_ffmpeg(),
                "-v",
                "error",
                "-nostdin",
                "-y",
                "-ss",
                "0.25",
                "-i",
                str(preview_path),
                "-frames:v",
                "1",
                "-vf",
                f"scale={width}:-2:flags=lanczos",
                "-q:v",
                "3",
                str(out_path),
            ]
        )
        return out_path.is_file() and out_path.stat().st_size > 100
    except PreCutError:
        return False


def extract_shot_thumbs(project_dir: Path, storyboard: dict[str, Any], library: dict[str, Any]) -> None:
    """Capture an accurate frame for every shot card after a save or preview."""
    project_dir = Path(project_dir).resolve()
    clips = _clip_map(library)
    try:
        action_bank = read_json(project_dir / "actions" / "action_bank.json")
        actions = {a.get("id"): a for a in action_bank.get("actions", []) if isinstance(a, dict)}
    except Exception:
        actions = {}
    out_dir = project_dir / "review" / "thumbs"
    out_dir.mkdir(parents=True, exist_ok=True)
    for shot in storyboard.get("shots", []):
        clip = clips.get(shot.get("source_id"))
        if not clip:
            continue
        final = out_dir / f"{shot['id']}.jpg"
        # When a shot still uses its matched action's untouched cut points, its
        # board image is the action's representative (peak) still — the same
        # still shown in the action bank. If the user trims the clip manually
        # we fall back to a frame from the new in/out range.
        action = actions.get(shot.get("action_id"))
        if (
            action
            and action.get("source_id") == shot.get("source_id")
            and abs(float(action.get("cut_in", -1)) - float(shot.get("source_in", -2))) <= 0.005
            and abs(float(action.get("cut_out", -1)) - float(shot.get("source_out", -2))) <= 0.005
        ):
            still = project_dir / str(action.get("still") or "")
            if still.is_file():
                try:
                    with PILImage.open(still) as im:
                        im.convert("RGB").resize((480, 270), PILImage.Resampling.LANCZOS).save(final, quality=92, optimize=True)
                    continue
                except Exception:
                    pass
        at = float(shot.get("source_in", 0.0)) + max(0.0, float(shot.get("source_duration", 0.0)) * 0.45)
        at = min(max(0.0, at), max(0.0, float(clip.get("duration", 0.0)) - 0.04))
        vf = "scale=480:270:force_original_aspect_ratio=increase:flags=lanczos,crop=480:270"
        temp = out_dir / f".{shot['id']}.tmp.jpg"
        try:
            run_process(
                [
                    find_ffmpeg(),
                    "-v",
                    "error",
                    "-nostdin",
                    "-y",
                    "-ss",
                    f"{at:.3f}",
                    "-i",
                    str(clip["path"]),
                    "-frames:v",
                    "1",
                    "-vf",
                    vf,
                    "-q:v",
                    "3",
                    str(temp),
                ]
            )
            if temp.is_file() and temp.stat().st_size > 100:
                os.replace(temp, final)
        except PreCutError:
            pass
        finally:
            if temp.exists():
                try:
                    temp.unlink()
                except OSError:
                    pass


def render_preview_mp4(project_dir: Path) -> dict[str, Any]:
    project_dir = Path(project_dir).resolve()
    project = ensure_project(project_dir)
    stage1 = stage1_approval_state(project_dir)
    if not stage1.get("effective"):
        raise PreCutError("请先完成阶段 1：在检阅台确认当前图片分镜，才会解锁阶段 2 动态预演。")
    settings = validate_settings(project.get("settings") or {})
    storyboard = read_json(project_dir / "storyboard" / "storyboard.json")
    library = load_library(project_dir)
    width, height = preview_dimensions(settings, max_side=960)
    out_path = project_dir / "review" / "animatic.mp4"
    info = _render(
        storyboard,
        library,
        width=width,
        height=height,
        fps=int(settings["fps"]),
        out_path=out_path,
        log_path=project_dir / "logs" / "render_preview.log",
        filter_path=project_dir / "logs" / "preview_filter.txt",
        final=False,
        settings=settings,
    )
    info["width"] = width
    info["height"] = height
    poster = project_dir / "review" / "poster.jpg"
    info["poster"] = str(poster) if _extract_poster(out_path, poster) else None
    return info


def _faststart_ok(path: Path) -> bool:
    try:
        with Path(path).open("rb") as handle:
            head = handle.read(8 * 1024 * 1024)
        return 0 <= head.find(b"moov") < head.find(b"mdat")
    except OSError:
        return False


def verify_final(
    path: Path,
    *,
    expected_duration: float | None = None,
    settings: dict[str, Any] | None = None,
    bitrate_tolerance: float = 0.08,
) -> dict[str, Any]:
    path = Path(path).expanduser().resolve()
    if not path.is_file():
        raise PreCutError(f"成片文件不存在：{path}")
    data = ffprobe_json(path)
    streams = data.get("streams", []) or []
    fmt = data.get("format", {}) or {}
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if video is None:
        raise PreCutError("成片没有视频流。")
    settings = validate_settings(settings or {}) if settings else None
    width = int(video.get("width") or 0)
    height = int(video.get("height") or 0)
    try:
        duration = float(fmt.get("duration") or video.get("duration") or 0.0)
    except (TypeError, ValueError):
        duration = 0.0
    fps_r = parse_fraction(video.get("r_frame_rate"))
    fps_avg = parse_fraction(video.get("avg_frame_rate"))
    try:
        video_bitrate_kbps = round(int(video.get("bit_rate") or 0) / 1000.0, 1)
    except (TypeError, ValueError):
        video_bitrate_kbps = 0.0
    audio_ch = int(audio.get("channels") or 0) if audio else 0
    checks: dict[str, dict[str, Any]] = {}

    def check(key: str, ok: bool, actual: Any, required: Any) -> None:
        checks[key] = {"ok": bool(ok), "actual": actual, "required": required}

    check("container_mp4", "mp4" in str(fmt.get("format_name", "")).lower(), fmt.get("format_name"), "mp4")
    check("codec_h264", str(video.get("codec_name", "")).lower() == "h264", video.get("codec_name"), "h264")
    check("pixel_format_yuv420p", video.get("pix_fmt") == "yuv420p", video.get("pix_fmt"), "yuv420p")
    if settings:
        expected_w, expected_h, expected_fps = settings["width"], settings["height"], settings["fps"]
        expected_bitrate = settings["video_bitrate_kbps"]
    else:
        expected_w, expected_h = width, height
        expected_fps = round(fps_avg or fps_r or 0, 3)
        expected_bitrate = video_bitrate_kbps
    check("width", width == expected_w, width, expected_w)
    check("height", height == expected_h, height, expected_h)
    sar = str(video.get("sample_aspect_ratio") or "1:1")
    check("sample_aspect_square", sar in {"1:1", "1/1", "0:1"}, sar, "1:1")
    dar = str(video.get("display_aspect_ratio") or "")
    check("display_aspect", bool(dar), dar, "reported")
    check("fps_avg", fps_avg is not None and abs(fps_avg - expected_fps) <= 0.01, fps_avg, expected_fps)
    check("fps_r", fps_r is not None and abs(fps_r - expected_fps) <= 0.01, fps_r, expected_fps)
    if settings:
        ratio = abs(video_bitrate_kbps - expected_bitrate) / expected_bitrate
        check(
            "video_bitrate",
            ratio <= bitrate_tolerance,
            video_bitrate_kbps,
            f"{expected_bitrate} kb/s ±{round(bitrate_tolerance * 100)}%",
        )
    if expected_duration is not None:
        tolerance = max(0.15, 2.0 / max(1, expected_fps))
        check("duration", abs(duration - expected_duration) <= tolerance, {"seconds": round(duration, 3), "delta": round(duration - expected_duration, 3)}, {"seconds": round(expected_duration, 3), "tolerance": round(tolerance, 3)})
    if settings and settings.get("keep_audio", True):
        check("audio_stream", audio is not None, bool(audio), True)
        if audio:
            check("audio_codec_aac", str(audio.get("codec_name", "")).lower() == "aac", audio.get("codec_name"), "aac")
            check("audio_sample_rate", str(audio.get("sample_rate", "")) == str(settings["audio_sample_rate"]), audio.get("sample_rate"), str(settings["audio_sample_rate"]))
            check("audio_stereo", audio_ch == 2, audio_ch, 2)
    else:
        check("audio_stream", audio is not None, bool(audio), True)
    check("faststart", _faststart_ok(path), _faststart_ok(path), True)
    result: dict[str, Any] = {
        "schema_version": 1,
        "file": str(path),
        "sha256": sha256_file(path),
        "size_bytes": path.stat().st_size,
        "duration": round(duration, 6),
        "format": {
            "container": fmt.get("format_name", ""),
            "format_long_name": fmt.get("format_long_name", ""),
            "size": int(fmt.get("size") or path.stat().st_size),
            "overall_bitrate_bps": int(float(fmt.get("bit_rate") or 0)),
            "duration": duration,
        },
        "video": {
            "codec": video.get("codec_name", ""),
            "profile": video.get("profile", ""),
            "width": width,
            "height": height,
            "pix_fmt": video.get("pix_fmt", ""),
            "sample_aspect_ratio": sar,
            "display_aspect_ratio": dar,
            "r_frame_rate": video.get("r_frame_rate", ""),
            "avg_frame_rate": video.get("avg_frame_rate", ""),
            "nb_frames": int(video.get("nb_frames") or 0),
            "bit_rate_bps": int(video.get("bit_rate") or 0),
            "bit_rate_kbps": video_bitrate_kbps,
            "duration": video.get("duration", ""),
        },
        "audio": {
            "codec": audio.get("codec_name", "") if audio else "",
            "profile": audio.get("profile", "") if audio else "",
            "sample_rate": audio.get("sample_rate", "") if audio else "",
            "channels": audio_ch,
            "channel_layout": audio.get("channel_layout", "") if audio else "",
            "bit_rate_bps": int(audio.get("bit_rate") or 0) if audio else 0,
        },
        "checks": checks,
        "ok": all(item["ok"] for item in checks.values()),
    }
    return result


def verification_markdown(result: dict[str, Any]) -> str:
    video = result["video"]
    audio = result["audio"]
    lines = [
        "# PreCut 成片验收报告",
        "",
        f"- 文件：`{result['file']}`",
        f"- 时长：**{result['duration']:.3f}s**",
        f"- 画面：**{video['width']}×{video['height']}** · {video['codec']} / {video['pix_fmt']} · {video['avg_frame_rate']} fps · **{video['bit_rate_kbps']} kb/s**",
        f"- 音频：{audio['codec']} {audio['channels']}ch / {audio['sample_rate']} Hz",
        f"- 文件大小：{result['size_bytes']} bytes · SHA-256 `{result['sha256']}`",
        f"- 验收结论：**{'通过' if result['ok'] else '未通过'}**",
        "",
        "| 检查项 | 结果 | 实测 | 要求 |",
        "|---|---|---|---|",
    ]
    for name, item in result["checks"].items():
        lines.append(f"| {name} | {'✅' if item['ok'] else '❌'} | {item['actual']} | {item['required']} |")
    lines += ["", "> 本报告来自 FFprobe 实测；码流验收窗口允许编码器产生小幅偏差。", ""]
    return "\n".join(lines)


def render_final(
    project_dir: Path,
    *,
    output_path: Path | None = None,
    approval: dict[str, Any] | None = None,
) -> dict[str, Any]:
    project_dir = Path(project_dir).resolve()
    project = ensure_project(project_dir)
    settings = validate_settings(project.get("settings") or {})
    storyboard = read_json(project_dir / "storyboard" / "storyboard.json")
    library = load_library(project_dir)
    name = f"PreCut_final_{settings['width']}x{settings['height']}_{settings['fps']}fps_{settings['video_bitrate_kbps']}k.mp4"
    out_path = Path(output_path).expanduser().resolve() if output_path else project_dir / "final" / name
    info = _render(
        storyboard,
        library,
        width=int(settings["width"]),
        height=int(settings["height"]),
        fps=int(settings["fps"]),
        out_path=out_path,
        log_path=project_dir / "logs" / "render_final.log",
        filter_path=project_dir / "logs" / "final_filter.txt",
        final=True,
        settings=settings,
    )
    verification = verify_final(out_path, expected_duration=float(storyboard["summary"]["total_duration"]), settings=settings)
    verification["render"] = info
    verification["storyboard_revision"] = storyboard.get("revision")
    if approval:
        verification["approval"] = {
            "reviewer": approval.get("reviewer"),
            "decided_at": approval.get("decided_at"),
            "storyboard_sha256": approval.get("storyboard_sha256"),
            "preview_sha256": approval.get("preview_sha256"),
        }
    write_json(project_dir / "final" / "verification.json", verification)
    write_text(project_dir / "final" / "final_report.md", verification_markdown(verification))
    if not verification["ok"]:
        failed = [name for name, item in verification["checks"].items() if not item["ok"]]
        raise PreCutError("成片已生成，但实测验收未通过：" + "、".join(failed) + "。请查看 final/verification.json。")
    return verification


def srt_time(seconds: float) -> str:
    millis = int(round(max(0.0, seconds) * 1000))
    hours, rem = divmod(millis, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    secs, msec = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{msec:03d}"


def write_srt(storyboard: dict[str, Any], path: Path) -> Path:
    lines: list[str] = []
    for index, shot in enumerate(storyboard.get("shots", []), start=1):
        text = str(shot.get("narration") or shot.get("text") or shot.get("heading") or "").strip()
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        lines += [str(index), f"{srt_time(shot['timeline_in'])} --> {srt_time(shot['timeline_out'])}", text, ""]
    return write_text(path, "\n".join(lines).rstrip() + "\n")


def preview_probe(path: Path) -> dict[str, Any]:
    data = ffprobe_json(path)
    fmt = data.get("format", {}) or {}
    streams = data.get("streams", []) or []
    video = next((s for s in streams if s.get("codec_type") == "video"), {})
    return {
        "duration": float(fmt.get("duration") or 0.0),
        "width": int(video.get("width") or 0),
        "height": int(video.get("height") or 0),
    }
