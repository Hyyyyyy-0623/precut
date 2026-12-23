from __future__ import annotations

import base64
import csv
import html
import io
import math
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont, ImageOps

from .media import validate_settings
from .render import write_srt
from .util import ensure_project, load_library, now_iso, read_json, write_text


def clock(seconds: float) -> str:
    seconds = max(0.0, float(seconds))
    minutes, sec = divmod(seconds, 60)
    return f"{int(minutes):02d}:{sec:04.1f}"


def _image_uri(path: Path) -> str | None:
    if not path.is_file():
        return None
    mime = "image/png" if path.suffix.lower() == ".png" else "image/jpeg"
    data = base64.b64encode(path.read_bytes()).decode("ascii")
    return f"data:{mime};base64,{data}"


def _shot_thumb(project_dir: Path, shot: dict[str, Any]) -> Path | None:
    shot_thumb = project_dir / "review" / "thumbs" / f"{shot['id']}.jpg"
    if shot_thumb.is_file():
        return shot_thumb
    clip_thumb = project_dir / "materials" / shot.get("source_id", "") / "thumb.jpg"
    return clip_thumb if clip_thumb.is_file() else None


def _png_font(size: int, bold: bool = False) -> ImageFont.ImageFont:
    names = ["msyhbd.ttc" if bold else "msyh.ttc", "segoeuib.ttf" if bold else "segoeui.ttf", "arialbd.ttf" if bold else "arial.ttf"]
    for name in names:
        for base in (r"C:\Windows\Fonts", "/usr/share/fonts/truetype/dejavu", "/usr/share/fonts/truetype/liberation", "/System/Library/Fonts/Supplemental"):
            try:
                return ImageFont.truetype(str(Path(base) / name), size)
            except OSError:
                continue
    return ImageFont.load_default()


def _wrap_pixels(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.ImageFont, max_width: int, max_lines: int = 2) -> list[str]:
    text = " ".join(str(text or "").split())
    if not text:
        return []
    lines: list[str] = []
    current = ""
    for ch in text:
        candidate = current + ch
        if draw.textlength(candidate, font=font) <= max_width or not current:
            current = candidate
        else:
            lines.append(current)
            current = ch
            if len(lines) >= max_lines:
                break
    if len(lines) < max_lines and current:
        lines.append(current)
    if len(lines) == max_lines and draw.textlength(lines[-1] + "…", font=font) > max_width:
        line = lines[-1]
        while line and draw.textlength(line + "…", font=font) > max_width:
            line = line[:-1]
        lines[-1] = line + "…"
    elif len(lines) == max_lines and len("".join(lines)) < len(text):
        # add an ellipsis when text was cut off at the line cap
        line = lines[-1]
        while line and draw.textlength(line + "…", font=font) > max_width:
            line = line[:-1]
        lines[-1] = line + "…"
    return lines


def render_image_storyboard_png(
    project_dir: Path,
    storyboard: dict[str, Any] | None = None,
) -> Path:
    """Render the stage-1 deliverable: a pure image contact board (no video)."""
    project_dir = Path(project_dir).resolve()
    storyboard = storyboard or read_json(project_dir / "storyboard" / "storyboard.json")
    shots = storyboard.get("shots", [])
    if not shots:
        raise ValueError("storyboard has no shots")
    cols = min(4, len(shots))
    rows = math.ceil(len(shots) / cols)
    card_w, image_h, body_h, gap = 400, 225, 155, 18
    card_h = image_h + body_h
    margin, header_h, footer_h = 52, 158, 64
    width = margin * 2 + cols * card_w + (cols - 1) * gap
    height = header_h + rows * card_h + (rows - 1) * gap + footer_h
    paper, ink, accent, ink_soft, line = "#F2EEE4", "#181B18", "#B64127", "#555B53", "#D9D2C2"
    image = Image.new("RGB", (width, height), paper)
    draw = ImageDraw.Draw(image)
    font_title = _png_font(46, True)
    font_sub = _png_font(15)
    font_brand = _png_font(17, True)
    font_heading = _png_font(20, True)
    font_text = _png_font(15)
    font_meta = _png_font(12)
    font_small = _png_font(11)
    font_badge = _png_font(13, True)

    draw.rectangle((margin, 42, margin + 13, 55), fill=accent)
    draw.text((margin + 22, 35), "PRECUT · 图片分镜预剪本", font=font_brand, fill=accent)
    draw.text((margin - 2, 62), str(storyboard.get("title") or "未命名脚本"), font=font_title, fill=ink)
    draw.text((margin, 121), "阶段 1 · 仅图片 · 不渲染视频 / 不成片 · 先检索素材，再人工确认图片分镜", font=font_sub, fill=ink_soft)
    summary = storyboard.get("summary", {})
    meta_right = f"{summary.get('shot_count', len(shots)):02d} SHOTS   /   {summary.get('total_duration', 0):.2f}s   /   REV r{storyboard.get('revision', 1)}"
    meta_w = draw.textlength(meta_right, font=font_meta)
    draw.text((width - margin - meta_w, 35), meta_right, font=font_meta, fill=ink_soft)
    draw.line((margin, header_h - 14, width - margin, header_h - 14), fill=ink, width=2)

    for i, shot in enumerate(shots):
        row, col = divmod(i, cols)
        x = margin + col * (card_w + gap)
        y = header_h + row * (card_h + gap)
        draw.rounded_rectangle((x, y, x + card_w, y + card_h), radius=8, fill="#FBF8F0", outline=line, width=1)
        thumb = _shot_thumb(project_dir, shot)
        if thumb is not None:
            try:
                with Image.open(thumb) as src:
                    fitted = ImageOps.fit(src.convert("RGB"), (card_w - 2, image_h), method=Image.Resampling.LANCZOS)
                mask = Image.new("L", fitted.size, 0)
                mask_draw = ImageDraw.Draw(mask)
                mask_draw.rounded_rectangle((0, 0, fitted.width, fitted.height), radius=8, fill=255)
                mask_draw.rectangle((0, fitted.height - 12, fitted.width, fitted.height), fill=255)
                image.paste(fitted, (x + 1, y + 1), mask)
            except Exception:
                draw.rectangle((x + 1, y + 1, x + card_w - 1, y + image_h), fill="#171B17")
        else:
            draw.rectangle((x + 1, y + 1, x + card_w - 1, y + image_h), fill="#171B17")
            draw.text((x + 18, y + image_h // 2 - 8), "NO IMAGE FRAME", font=font_meta, fill="#7F8276")
        badge_label = f"S{int(shot.get('order', i + 1)):03d} · SHOT {i + 1:02d}"
        badge_w = int(draw.textlength(badge_label, font=font_badge)) + 18
        draw.rounded_rectangle((x + 14, y + 13, x + 14 + badge_w, y + 40), radius=4, fill="#171A18")
        draw.text((x + 22, y + 17), badge_label, font=font_badge, fill="#FFF8ED")
        duration = f"{clock(shot.get('timeline_in', 0))}–{clock(shot.get('timeline_out', 0))}"
        dur_w = draw.textlength(duration, font=font_meta)
        draw.rounded_rectangle((x + card_w - dur_w - 24, y + image_h - 32, x + card_w - 10, y + image_h - 10), radius=4, fill="#171A18")
        draw.text((x + card_w - dur_w - 17, y + image_h - 29), duration, font=font_meta, fill="#FFF8ED")
        ty = y + image_h + 13
        draw.text((x + 16, ty), str(shot.get("heading") or "未命名镜头")[:24], font=font_heading, fill=ink)
        ty += 30
        for line_text in _wrap_pixels(draw, str(shot.get("text") or ""), font_text, card_w - 34, 2):
            draw.text((x + 16, ty), line_text, font=font_text, fill=ink_soft)
            ty += 23
        match_score = (shot.get("match") or {}).get("score", 0)
        flags = shot.get("flags") or []
        flag_text = "  ·  ⚠ 低把握" if "weak_match" in flags else ("  ·  ⚠ 不足" if "short_clip" in flags else ("  ·  ⚠ 偏长" if "long_clip" in flags else ""))
        action_prefix = f"{shot.get('action_id')} · " if shot.get("action_id") else ""
        meta = f"{action_prefix}{shot.get('source_id', '')} · {float(shot.get('source_in', 0)):.2f}–{float(shot.get('source_out', 0)):.2f}s · ×{float(shot.get('speed', 1)):g} · 匹配 {float(match_score):.0f}{flag_text}"
        draw.text((x + 16, y + card_h - 28), meta[:58], font=font_small, fill=accent if flags else ink_soft)

    footer_y = height - footer_h + 16
    draw.line((margin, footer_y - 12, width - margin, footer_y - 12), fill=line, width=1)
    draw.text((margin, footer_y), "阶段 1 输出：只有图片分镜与文字，不包含视频、音频或成片。确认图片分镜后才解锁阶段 2 动态预演。", font=font_small, fill=ink_soft)
    footer_right = "PreCut 预剪台  ·  图片分镜预剪本"
    draw.text((width - margin - draw.textlength(footer_right, font=font_small), footer_y), footer_right, font=font_small, fill=ink_soft)
    out_dir = project_dir / "storyboard"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / "image-storyboard.png"
    image.save(out_path, format="PNG", optimize=True)
    return out_path


def storyboard_markdown(storyboard: dict[str, Any]) -> str:
    summary = storyboard.get("summary", {})
    lines = [
        f"# PreCut 预剪分镜本 · {storyboard.get('title', '未命名脚本')}",
        "",
        f"- 项目：{storyboard.get('project_name') or ''}",
        f"- 版本：r{storyboard.get('revision')} · 生成时间 {now_iso()}",
        f"- 镜头：{summary.get('shot_count', 0)} 个 · 成片预计 **{summary.get('total_duration', 0):.3f}s**",
        f"- 目标时长合计：{summary.get('target_duration_sum', 0):.3f}s；低把握匹配 {summary.get('weak_count', 0)} 个；时长不足 {summary.get('short_count', 0)} 个",
        f"- 输出：{summary.get('output', {}).get('width')}×{summary.get('output', {}).get('height')} / {summary.get('output', {}).get('fps')}fps / {summary.get('output', {}).get('video_bitrate_kbps')}kb/s",
        "",
    ]
    if storyboard.get("warnings"):
        lines += ["> **需留意**", ""] + [f"> - {w}" for w in storyboard["warnings"]] + [""]
    lines += ["| 镜号 | 成片时间 | 脚本画面 / 文案 | 检索素材 | 源入出点 | 倍速 | 匹配 |", "|---|---|---|---|---|---|---|"]
    for shot in storyboard.get("shots", []):
        text = f"**{shot.get('heading', '')}**<br>{shot.get('text', '')}".replace("\n", " ").replace("|", "\\|")
        src = f"{shot.get('action_id') + ' · ' if shot.get('action_id') else ''}{shot.get('source_id')} · {shot.get('source_title')}".replace("|", "\\|")
        flags = "⚠ " + "、".join(shot.get("flags", [])) if shot.get("flags") else ""
        score = (shot.get("match") or {}).get("score", 0)
        lines.append(
            f"| {shot['id']} | {clock(shot['timeline_in'])}–{clock(shot['timeline_out'])} | {text} | {src} | "
            f"{shot['source_in']:.2f}–{shot['source_out']:.2f}s | ×{shot['speed']:g} | {score} {flags} |"
        )
    lines += ["", "> 本文件是阶段 1 图片分镜本的阅读用导出；交互编辑、阶段 1 确认与后续动态预演请打开 `precut serve` 检阅台。", ""]
    return "\n".join(lines)


def storyboard_csv(storyboard: dict[str, Any]) -> str:
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer)
    writer.writerow(
        [
            "shot_id",
            "order",
            "heading",
            "script_text",
            "narration",
            "keywords",
            "target_duration_s",
            "timeline_in_s",
            "timeline_out_s",
            "duration_s",
            "action_id",
            "source_id",
            "source_title",
            "source_filename",
            "source_in_s",
            "source_out_s",
            "speed",
            "framing",
            "focus_x",
            "focus_y",
            "audio",
            "match_score",
            "match_reasons",
            "flags",
            "thumbnail",
        ]
    )
    for shot in storyboard.get("shots", []):
        framing = shot.get("framing") or {}
        writer.writerow(
            [
                shot.get("id", ""),
                shot.get("order", ""),
                shot.get("heading", ""),
                shot.get("text", ""),
                shot.get("narration", ""),
                "、".join(shot.get("keywords", [])),
                shot.get("target_duration", ""),
                shot.get("timeline_in", ""),
                shot.get("timeline_out", ""),
                shot.get("duration", ""),
                shot.get("action_id", ""),
                shot.get("source_id", ""),
                shot.get("source_title", ""),
                shot.get("source_filename", ""),
                shot.get("source_in", ""),
                shot.get("source_out", ""),
                shot.get("speed", ""),
                framing.get("mode", ""),
                framing.get("focus_x", ""),
                framing.get("focus_y", ""),
                "on" if shot.get("audio", True) else "muted",
                (shot.get("match") or {}).get("score", ""),
                "；".join((shot.get("match") or {}).get("reasons", [])),
                "、".join(shot.get("flags", [])),
                f"review/thumbs/{shot.get('id')}.jpg",
            ]
        )
    return buffer.getvalue()


def _doc_css() -> str:
    return """
:root{--paper:#f4f0e6;--paper2:#fbf8f0;--ink:#171a18;--muted:#65675e;--line:#d7d0bf;--accent:#e75737;--teal:#226c64;--gold:#cba23a}
*{box-sizing:border-box}body{margin:0;background:var(--paper);color:var(--ink);font-family:"Microsoft YaHei","PingFang SC","Noto Sans CJK SC",sans-serif;line-height:1.7}
.book{max-width:1400px;margin:auto;padding:40px 44px 64px}
.mast{display:flex;justify-content:space-between;align-items:flex-start;gap:30px;border-bottom:2px solid var(--ink);padding-bottom:22px;margin-bottom:28px}
.brand{font-size:15px;letter-spacing:.2em;font-weight:800;color:var(--accent);text-transform:uppercase}.brand span{display:inline-block;width:12px;height:12px;background:var(--accent);margin-right:9px}
.mast h1{font-family:"SimSun","Songti SC","Noto Serif CJK SC",serif;font-size:44px;line-height:1.25;margin:12px 0 6px;letter-spacing:.02em}
.sub{color:var(--muted);font-size:14px}.issue{text-align:right;font-family:Consolas,monospace;font-size:12px;color:var(--muted);white-space:nowrap;padding-top:6px}
.issue strong{display:block;color:var(--accent);font:700 28px Georgia,serif;margin-bottom:5px}
.stats{display:grid;grid-template-columns:repeat(4,1fr);gap:12px;margin:24px 0}
.stat{background:var(--paper2);border:1px solid var(--line);padding:16px 18px;border-radius:2px}
.stat b{font:700 30px Georgia,serif;display:block;line-height:1.1}.stat small{display:block;color:var(--muted);font-size:11px;letter-spacing:.12em;text-transform:uppercase;margin-top:6px}
.warnings{border-left:4px solid var(--accent);background:#f8e8df;padding:14px 20px;margin:22px 0 28px;font-size:13px}.warnings b{display:block;margin-bottom:6px}.warnings ul{margin:0;padding-left:20px}
.rule{display:flex;align-items:center;gap:14px;margin:34px 0 18px;color:var(--muted);font-size:12px;letter-spacing:.15em;text-transform:uppercase}.rule:after{content:"";height:1px;background:var(--line);flex:1}
.cards{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:22px}
.card{background:var(--paper2);border:1px solid var(--line);border-radius:4px;overflow:hidden;break-inside:avoid;box-shadow:0 5px 18px rgba(35,29,15,.05)}
.frame{position:relative;aspect-ratio:16/9;background:#121513;overflow:hidden}.frame img{display:block;width:100%;height:100%;object-fit:cover}
.noimg{width:100%;height:100%;display:flex;align-items:center;justify-content:center;color:#7d8178;font:12px monospace}
.badge{position:absolute;left:14px;top:12px;background:#171a18;color:#faf3e6;font:700 12px Consolas,monospace;padding:5px 9px;letter-spacing:.08em}
.tc{position:absolute;right:14px;bottom:12px;background:rgba(18,21,19,.86);color:#fcf3df;font:12px Consolas,monospace;padding:5px 9px}
.card-body{padding:18px 20px 17px}.eyebrow{display:flex;justify-content:space-between;color:var(--accent);font:700 11px Consolas,monospace;letter-spacing:.1em;text-transform:uppercase}
.eyebrow em{font-style:normal;color:var(--muted);font-weight:400}.card h2{font-size:20px;line-height:1.35;margin:8px 0 9px}
.script{font-family:"SimSun","Songti SC","Noto Serif CJK SC",serif;font-size:17px;line-height:1.8;margin:0 0 14px;min-height:2.8em}
.meta{display:flex;flex-wrap:wrap;gap:6px 8px;align-items:center;font-size:11px;color:var(--muted);border-top:1px solid var(--line);padding-top:12px}
.chip{border:1px solid var(--line);padding:3px 8px;border-radius:20px;background:#f7f3e9}.chip.warn{border-color:#da8a70;color:#a83d25;background:#fcebe3}
.why{font-size:12px;color:var(--muted);margin-top:9px}.why b{color:var(--teal);font-weight:600}
.foot{margin-top:34px;border-top:1px solid var(--line);padding-top:16px;display:flex;justify-content:space-between;color:var(--muted);font-size:11px;letter-spacing:.03em}
@media(max-width:880px){.book{padding:22px 16px}.mast{display:block}.issue{text-align:left;margin-top:14px}.stats{grid-template-columns:repeat(2,1fr)}.cards{grid-template-columns:1fr}.mast h1{font-size:32px}}
@media print{body{background:#fff}.book{padding:16px 18px;max-width:none}.cards{grid-template-columns:repeat(2,1fr);gap:14px}.card{box-shadow:none}.stats{grid-template-columns:repeat(4,1fr)}.rule{margin-top:20px}.card{page-break-inside:avoid}.mast h1{font-size:30px}}
"""


def render_storyboard_html(
    project_dir: Path,
    *,
    storyboard: dict[str, Any] | None = None,
    library: dict[str, Any] | None = None,
    approval_label: str | None = None,
) -> str:
    project_dir = Path(project_dir).resolve()
    project = ensure_project(project_dir)
    storyboard = storyboard or read_json(project_dir / "storyboard" / "storyboard.json")
    library = library or load_library(project_dir)
    summary = storyboard.get("summary", {})
    output = summary.get("output", {})
    if approval_label is None:
        try:
            from .review import approval_state, preview_dirty, stage1_approval_state

            final_state = approval_state(project_dir)
            s1 = stage1_approval_state(project_dir)
            dirty, _ = preview_dirty(project_dir)
            if final_state.get("status") == "approved" and final_state.get("effective"):
                approval_label = "阶段 3 · 最终确认已通过"
            elif final_state.get("status") == "rejected":
                approval_label = "最终确认已退回"
            elif s1.get("effective") and not dirty:
                approval_label = "图片分镜已确认 · 动态预演待最终确认"
            elif s1.get("effective"):
                approval_label = "图片分镜已确认 · 待生成动态预演"
            elif s1.get("status") == "stale":
                approval_label = "图片分镜有修改 · 待重新确认"
            else:
                approval_label = "阶段 1 · 图片分镜待确认"
        except Exception:
            approval_label = "阶段 1 · 图片分镜待确认"
    cards: list[str] = []
    for index, shot in enumerate(storyboard.get("shots", []), start=1):
        image_path = _shot_thumb(project_dir, shot)
        image = _image_uri(image_path) if image_path else None
        frame = (
            f'<img src="{image}" alt="{html.escape(shot.get("heading", "镜头"))}">'
            if image
            else '<div class="noimg">NO PREVIEW FRAME</div>'
        )
        score = (shot.get("match") or {}).get("score", 0)
        reasons = "；".join((shot.get("match") or {}).get("reasons", [])) or "手动选择"
        flags = shot.get("flags") or []
        flag_html = "".join(
            f'<span class="chip warn">{html.escape({"weak_match": "低把握匹配", "short_clip": "素材时长不足"}.get(flag, flag))}</span>'
            for flag in flags
        )
        framing = shot.get("framing") or {}
        mode_label = {"crop": "主体裁切", "blur_pad": "完整画面·模糊衬底"}.get(framing.get("mode"), str(framing.get("mode", "")))
        audio_label = "保留原声" if shot.get("audio") else "本段静音"
        cards.append(
            f"""
<article class="card">
  <div class="frame">{frame}<span class="badge">SHOT {index:02d} · {html.escape(shot.get('id', ''))}</span><span class="tc">{clock(shot['timeline_in'])} — {clock(shot['timeline_out'])}</span></div>
  <div class="card-body">
    <div class="eyebrow"><span>SCRIPT BEAT {index:02d}</span><em>{html.escape(shot.get('action_id') or '—')} · {html.escape(shot.get('source_id', ''))} · MATCH {float(score):.0f}</em></div>
    <h2>{html.escape(shot.get('heading') or '未命名镜头')}</h2>
    <p class="script">{html.escape(shot.get('text') or '')}</p>
    <div class="meta">
      <span class="chip">{shot.get('duration', 0):.2f}s / 标的 {shot.get('target_duration', 0):.2f}s</span>
      <span class="chip">源 {float(shot.get('source_in', 0)):.2f}–{float(shot.get('source_out', 0)):.2f}s</span>
      <span class="chip">×{float(shot.get('speed', 1)):g}</span>
      <span class="chip">{html.escape(mode_label)}</span>
      <span class="chip">{audio_label}</span>
      {flag_html}
    </div>
    <p class="why"><b>素材</b> {html.escape(shot.get('source_title') or '')} <span style="opacity:.55">·</span> <b>检索依据</b> {html.escape(reasons)}</p>
  </div>
</article>"""
        )
    warnings_html = ""
    if storyboard.get("warnings"):
        warnings_html = '<div class="warnings"><b>确认前请留意</b><ul>' + "".join(
            f"<li>{html.escape(w)}</li>" for w in storyboard["warnings"]
        ) + "</ul></div>"
    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>预剪分镜本 · {html.escape(storyboard.get('title', '未命名脚本'))}</title><style>{_doc_css()}</style></head>
<body><main class="book">
  <header class="mast">
    <div><div class="brand"><span></span>PRECUT · 预剪分镜本</div><h1>{html.escape(storyboard.get('title', '未命名脚本'))}</h1><div class="sub">项目 {html.escape(project.get('name', ''))} · 拍摄/选材依据文字脚本自动检索，经人工可编辑分镜后确认</div></div>
    <div class="issue"><strong>{html.escape(approval_label)}</strong>REVISION r{storyboard.get('revision', 1)}<br>{html.escape(now_iso()[:16].replace('T', ' '))}</div>
  </header>
  <section class="stats">
    <div class="stat"><b>{summary.get('shot_count', 0):02d}</b><small>STORY BEATS / 镜头</small></div>
    <div class="stat"><b>{summary.get('total_duration', 0):.1f}<small style="display:inline">s</small></b><small>EST. RUNTIME / 预剪时长</small></div>
    <div class="stat"><b>{summary.get('unique_clip_count', 0):02d}</b><small>CLIPS USED / 使用素材</small></div>
    <div class="stat"><b>{int(float(output.get('width', 0)))}×{int(float(output.get('height', 0)))}</b><small>{html.escape(str(output.get('aspect_ratio', '')))} · {output.get('fps', '')} FPS · {output.get('video_bitrate_kbps', '')} KB/S</small></div>
  </section>
  {warnings_html}
  <div class="rule">01 / 分镜顺序与剪辑标的 · Shot-by-shot pre-cut plan</div>
  <section class="cards">{''.join(cards)}</section>
  <footer class="foot"><span>PreCut 预剪台 · 阶段 1 图片分镜预剪本 · 仅图片，不含视频/音频/成片。</span><span>确认图片分镜后才解锁阶段 2 动态预演；最终成片仅在最终确认后生成。</span></footer>
</main></body></html>"""


def write_storyboard_documents(project_dir: Path, *, approval_label: str | None = None) -> dict[str, str]:
    project_dir = Path(project_dir).resolve()
    ensure_project(project_dir)
    storyboard = read_json(project_dir / "storyboard" / "storyboard.json")
    library = load_library(project_dir)
    out_dir = project_dir / "storyboard"
    out_dir.mkdir(parents=True, exist_ok=True)
    html_path = write_text(out_dir / "storyboard.html", render_storyboard_html(project_dir, storyboard=storyboard, library=library, approval_label=approval_label))
    image_path = render_image_storyboard_png(project_dir, storyboard)
    md_path = write_text(out_dir / "storyboard.md", storyboard_markdown(storyboard))
    csv_path = write_text(out_dir / "storyboard.csv", "\ufeff" + storyboard_csv(storyboard))
    srt_path = write_srt(storyboard, out_dir / "subtitles.srt")
    return {"html": str(html_path), "image": str(image_path), "md": str(md_path), "csv": str(csv_path), "srt": str(srt_path)}
