from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from . import __version__
from .actions import (
    DEFAULT_MAX_ACTION,
    DEFAULT_MIN_ACTION,
    DEFAULT_MIN_VISUAL_DIFF,
    build_action_bank,
    ensure_action_bank,
    load_action_bank,
)
from .docgen import write_storyboard_documents
from .matching import (
    load_storyboard,
    rank_actions,
    save_manual_edit,
    write_initial_storyboard,
)
from .media import (
    DEFAULT_SETTINGS,
    annotate_library,
    init_project,
    load_library,
    scan_source,
    validate_settings,
)
from .online import add_direct_url, search_and_download, search_online
from .render import extract_shot_thumbs, render_final, render_preview_mp4, verify_final
from .review import (
    approval_state,
    preview_dirty,
    project_state,
    publish_review,
    read_final_status,
    record_decision,
    record_stage1_decision,
    stage1_approval_state,
    status_summary,
)
from .scriptparse import extract_keywords, load_script_file, write_script
from .util import (
    PreCutError,
    ensure_project,
    find_ffmpeg,
    find_ffprobe,
    now_iso,
    read_json,
    seconds_short,
    write_json,
)
from .web import serve_ui


def _print_json(data: Any) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def _project(args: argparse.Namespace) -> Path:
    return Path(args.project).expanduser().resolve()


def cmd_doctor(args: argparse.Namespace) -> int:
    report: dict[str, Any] = {
        "precut": __version__,
        "platform": sys.platform,
        "python": sys.version.split()[0],
        "ready": False,
    }
    try:
        ffmpeg = find_ffmpeg()
        ffprobe = find_ffprobe()
        report["ffmpeg"] = {"ok": True, "path": str(ffmpeg), "ffprobe": str(ffprobe)}
    except PreCutError as exc:
        report["ffmpeg"] = {"ok": False, "error": str(exc)}
    try:
        import numpy
        import PIL

        report["python_modules"] = {"ok": True, "pillow": PIL.__version__, "numpy": numpy.__version__}
    except Exception as exc:  # noqa: BLE001
        report["python_modules"] = {"ok": False, "error": str(exc)}
    report["ready"] = bool(report["ffmpeg"].get("ok") and report["python_modules"].get("ok"))
    _print_json(report)
    return 0 if report["ready"] else 1


def cmd_app(args: argparse.Namespace) -> int:
    from .hub import run_hub

    projects_dir = (
        Path(args.projects_dir).expanduser().resolve()
        if args.projects_dir
        else Path.home() / "Documents" / "PreCut Projects"
    )
    run_hub(projects_dir, host=args.host, port=args.port, open_browser=args.open)
    return 0


def _settings_from_args(args: argparse.Namespace) -> dict[str, Any]:
    preset = {
        "16:9": (1920, 1080),
        "9:16": (1080, 1920),
        "1:1": (1080, 1080),
        "4:5": (1080, 1350),
        "4:3": (1440, 1080),
    }
    aspect = getattr(args, "aspect", "16:9") or "16:9"
    if aspect not in preset:
        raise PreCutError("aspect 支持 16:9 / 9:16 / 1:1 / 4:5 / 4:3。")
    default_w, default_h = preset[aspect]
    width = getattr(args, "width", None) or default_w
    height = getattr(args, "height", None) or default_h
    settings = dict(DEFAULT_SETTINGS)
    settings.update(
        {
            "width": width,
            "height": height,
            "fps": getattr(args, "fps", None) or 30,
            "video_bitrate_kbps": getattr(args, "bitrate", None) or 8000,
        }
    )
    return validate_settings(settings)


def cmd_init(args: argparse.Namespace) -> int:
    project_dir = _project(args)
    settings = _settings_from_args(args)
    source = Path(args.source).expanduser().resolve() if args.source else None
    project = init_project(
        project_dir,
        source_dir=source,
        name=args.name,
        settings=settings,
        recursive=not args.no_recursive,
    )
    library = load_library(project_dir)
    print(f"已创建 PreCut 项目：{project_dir}")
    print(f"素材：{len(library.get('clips', []))} 条 · 目标输出：{settings['width']}×{settings['height']} {settings['aspect_ratio']} / {settings['fps']}fps / {settings['video_bitrate_kbps']}kb/s")
    if not library.get("clips"):
        print("提示：还没有素材，可用 precut scan --source <文件夹>、precut search-online 或 precut add-url 添加。")
    return 0


def cmd_scan(args: argparse.Namespace) -> int:
    project_dir = _project(args)
    project = ensure_project(project_dir)
    sources: list[Path] = []
    if args.source:
        sources.append(Path(args.source).expanduser().resolve())
    else:
        sources = [Path(p) for p in project.get("source_dirs", [])]
    if not sources:
        raise PreCutError("项目没有素材文件夹；请用 precut scan --source <文件夹> 指定。")
    if args.no_recursive:
        p = read_json(project_dir / "project.json")
        p["recursive"] = False
        write_json(project_dir / "project.json", p)
    total_added = 0
    for source in sources:
        result = scan_source(project_dir, source)
        total_added += len(result["added"])
        print(f"扫描 {source}：新增 {len(result['added'])} 条，刷新 {len(result['updated'])} 条")
        for clip in result["added"]:
            print(f"  {clip['id']}  {clip['filename']}  {clip['duration']:.2f}s  {clip['display_width']}×{clip['display_height']}  {'有声' if clip['has_audio'] else '无声'}")
        errors = result.get("errors") or []
        if errors:
            print(f"  {len(errors)} 条扫描警告，详见 library.json", file=sys.stderr)
    print(f"本次共新增 {total_added} 条素材。")
    return 0


def cmd_annotate(args: argparse.Namespace) -> int:
    project_dir = _project(args)
    data = read_json(Path(args.file).expanduser().resolve())
    result = annotate_library(project_dir, data)
    print(f"已合并 {len(result['changed'])} 条素材标注。")
    for item in result["changed"]:
        print(f"  {item['id']}  {item['title']}  ·  {item['segments']} 个片段时间段")
    return 0


def _print_candidate(candidate: dict[str, Any], index: int = 0) -> None:
    prefix = f"{index}. " if index else ""
    action = f"{candidate.get('action_id')} · " if candidate.get("action_id") else ""
    note = f"  ⚠ {candidate['note']}" if candidate.get("note") else ""
    print(
        f"{prefix}{action}{candidate.get('clip_id')} · {candidate.get('clip_title')}  "
        f"[{candidate.get('source_in', 0):.2f}–{candidate.get('source_out', 0):.2f}s / ×{candidate.get('speed', 1):g}]  "
        f"匹配 {candidate.get('score', 0):g}  ·  {'；'.join(candidate.get('reasons', [])[:3])}{note}"
    )


def cmd_search(args: argparse.Namespace) -> int:
    project_dir = _project(args)
    library = load_library(project_dir)
    bank = ensure_action_bank(project_dir)
    candidates = rank_actions(
        bank,
        library,
        text=args.query,
        keywords=extract_keywords(args.query),
        target_duration=args.target_duration,
        limit=args.limit,
    )
    if args.json:
        _print_json(candidates)
        return 0
    print(f"检索「{args.query}」：{len(candidates)} 个动作候选（按动作单元排序；自动匹配分镜时会按镜头文案排序）")
    for index, candidate in enumerate(candidates, start=1):
        _print_candidate(candidate, index)
    return 0


def cmd_actions(args: argparse.Namespace) -> int:
    project_dir = _project(args)
    ensure_project(project_dir)
    bank = build_action_bank(
        project_dir,
        min_action=float(args.min_action),
        max_action=float(args.max_action),
        analysis_fps=float(args.analysis_fps),
        min_visual_diff=float(args.min_visual_diff),
    )
    print(
        f"动作拆解完成：{bank.get('total_actions', 0)} 个动作 · "
        f"{len(bank.get('clips', []))} 条素材 · {bank.get('labeled_action_count', 0)} 个已有语义标注"
    )
    for clip in bank.get("clips", []):
        print(f"  {clip['source_id']}  {clip['clip_title']}  ·  {clip['action_count']} 个动作  ·  {clip['cut_source']}")
    for warning in bank.get("warnings", []):
        print(f"  ⚠ {warning}", file=sys.stderr)
    print("动作库：actions/action_bank.html（静帧+剪辑点）、actions/action_bank.json / action_bank.csv")
    print("每条动作的静帧：actions/A####/still.jpg（起始/峰值/结束：start.jpg / still.jpg / end.jpg；对照条：strip.jpg）")
    if bank.get("labeled_action_count", 0) < bank.get("total_actions", 0):
        print("部分动作尚无逐动作语义标注：读 actions/A####/strip.jpg 后写回 annotations.json（actions 的 segments/start/end/tags/description），再运行 actions 或直接 match。")
    print("下一步：运行 precut match（自动使用动作库匹配，仍然只生成阶段 1 图片分镜本）。")
    return 0


def cmd_search_online(args: argparse.Namespace) -> int:
    project_dir = _project(args)
    ensure_project(project_dir)
    queries: list[str] = []
    if args.from_script:
        script = load_script(project_dir)
        for shot in script.get("shots", []):
            query = " ".join(shot.get("keywords", [])[:4]).strip() or shot.get("heading") or shot.get("text", "")[:24]
            queries.append(query)
    elif args.query:
        queries = [args.query]
    else:
        raise PreCutError("需要 --query \"检索词\" 或 --from-script。")
    if not queries:
        raise PreCutError("脚本里没有可用于检索的文案/关键词。")
    failed = 0
    imported_total = 0
    for query in queries:
        print(f"\n在线检索「{query}」 · provider={args.provider}")
        try:
            results = search_online(query, provider=args.provider, limit=args.limit)
        except PreCutError as exc:
            failed += 1
            print(f"  检索失败：{exc}", file=sys.stderr)
            continue
        if not results:
            print("  没有返回结果；可换检索词或 provider。")
            continue
        for index, item in enumerate(results, start=1):
            print(
                f"  {index}. {item.get('title')}  ·  {item.get('provider')}  ·  "
                f"许可 {((item.get('license') or {}).get('name') or '未提供')}  ·  {item.get('page_url')}"
            )
        if args.download and args.download > 0:
            from .online import download_candidate

            # download argument means "per query" in --from-script mode.
            per_count = args.download if args.from_script else min(len(results), args.download)
            for index, candidate in enumerate(results[:per_count], start=1):
                try:
                    clip = download_candidate(project_dir, candidate, index=index)
                    imported_total += 1
                    print(f"  ↳ 已下载并入库：{clip['id']}  {clip['filename']}  {clip['duration']:.2f}s")
                except PreCutError as exc:
                    print(f"  ↳ 下载失败：{exc}", file=sys.stderr)
        if args.out:
            out = Path(args.out).expanduser().resolve()
            out.parent.mkdir(parents=True, exist_ok=True)
            write_json(out, {"query": query, "provider": args.provider, "candidates": results})
    print(f"\n完成在线检索：{len(queries)} 条查询，{failed} 条失败，本次下载入库 {imported_total} 条。")
    if imported_total:
        print("请核对 downloads/attributions.json 中的来源与许可；在线素材不会自动获得使用授权。")
    return 0


def cmd_add_url(args: argparse.Namespace) -> int:
    project_dir = _project(args)
    tags = [t.strip() for t in (args.tags or "").split(",") if t.strip()]
    clip = add_direct_url(
        project_dir,
        url=args.url,
        title=args.title,
        description=args.description or "",
        tags=tags,
        page_url=args.page_url,
        license_name=args.license_name,
    )
    print(f"已下载并入库：{clip['id']}  {clip['filename']}  {clip['duration']:.2f}s")
    return 0


def cmd_script(args: argparse.Namespace) -> int:
    project_dir = _project(args)
    if args.file and args.text:
        raise PreCutError("--file 和 --text 只能二选一。")
    if args.file:
        path = Path(args.file).expanduser().resolve()
        text = load_script_file(path)
        source = path
    elif args.text:
        text = args.text
        source = None
    else:
        raise PreCutError("需要 --file <脚本.txt/md> 或 --text \"脚本文字\"。")
    script = write_script(
        project_dir,
        text,
        title=args.title,
        default_duration=args.default_duration,
        split_mode=args.split_mode,
        source_path=source,
        chars_per_second=args.chars_per_second,
    )
    print(f"脚本已拆解：{len(script['shots'])} 个镜头 · 标题「{script['title']}」")
    total = sum(float(s["target_duration"]) for s in script["shots"])
    for shot in script["shots"]:
        print(
            f"  {shot['id']}  {shot['target_duration']:.1f}s  {shot['heading']}  "
            f"[{', '.join(shot['keywords'][:4])}]"
        )
    print(f"目标时长合计：{total:.2f}s。可用 precut match --project <项目> 自动检索并生成图片分镜预剪本。")
    for warning in script.get("warnings", []):
        print(f"  ⚠ {warning}", file=sys.stderr)
    return 0


def cmd_match(args: argparse.Namespace) -> int:
    project_dir = _project(args)
    ensure_project(project_dir)
    storyboard = write_initial_storyboard(project_dir)
    library = load_library(project_dir)
    extract_shot_thumbs(project_dir, storyboard, library)
    write_storyboard_documents(project_dir)
    summary = storyboard["summary"]
    bank = load_action_bank(project_dir) or {}
    print(f"阶段 1 图片分镜已生成：r{storyboard['revision']} · {summary['shot_count']} 个镜头 · {summary['total_duration']:.3f}s（仅图片，尚未渲染视频）")
    print(f"  低把握匹配 {summary['weak_count']} 个 · 素材时长不足 {summary['short_count']} 个 · 使用 {summary['unique_clip_count']} 条素材")
    print(f"  动作库 {bank.get('total_actions', 0)} 个动作（{bank.get('labeled_action_count', 0)} 个有语义标注）· 匹配以动作单元为候选")
    for shot in storyboard["shots"]:
        match = shot.get("match") or {}
        print(
            f"  {shot['id']}  {shot['heading']}  →  {shot.get('action_id') or '-'} · {shot['source_id']} {shot['source_title']} "
            f"[{shot['source_in']:.2f}–{shot['source_out']:.2f}s]  匹配 {match.get('score', 0):g}"
        )
    for warning in storyboard.get("warnings", []):
        print(f"  ⚠ {warning}", file=sys.stderr)
    print("图片分镜本：storyboard/storyboard.html 与 storyboard/image-storyboard.png；动作库存于 actions/")
    print("下一步：precut serve --project <项目> 检阅图片分镜；用户确认阶段 1 后才会解锁阶段 2 动态预演。")
    return 0


def cmd_render_preview(args: argparse.Namespace) -> int:
    project_dir = _project(args)
    ensure_project(project_dir)
    s1 = stage1_approval_state(project_dir)
    if not s1.get("effective"):
        raise PreCutError(
            "阶段 1 图片分镜尚未确认，不能生成视频。"
            "请先让用户审阅图片分镜本，再在检阅台确认阶段 1，或运行 precut approve-stage1。"
        )
    library = load_library(project_dir)
    storyboard = load_storyboard(project_dir)
    extract_shot_thumbs(project_dir, storyboard, library)
    write_storyboard_documents(project_dir)
    info = render_preview_mp4(project_dir)
    manifest = publish_review(project_dir, info)
    write_storyboard_documents(project_dir)
    print(f"阶段 2 动态预演已生成：{Path(info['path']).resolve()}")
    print(f"  预览指纹：{manifest['preview_sha256']}")
    print(f"  分镜指纹：{manifest['storyboard_sha256']}")
    print(f"  分镜本：{project_dir / 'storyboard' / 'storyboard.html'}")
    print("下一步：precut serve --project <项目> 打开检阅台审阅；最终确认后才会自动成片。")
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    serve_ui(_project(args), host=args.host, port=args.port)
    return 0


def _record_cli(args: argparse.Namespace, decision: str) -> int:
    project_dir = _project(args)
    state = record_decision(project_dir, decision=decision, reviewer=args.reviewer, note=args.note or "")
    if (project_dir / "storyboard" / "storyboard.json").is_file():
        write_storyboard_documents(project_dir)
    print(f"审核结论已记录：{state['status']}（{args.reviewer}）")
    return 0


def cmd_approve(args: argparse.Namespace) -> int:
    return _record_cli(args, "approved")


def cmd_approve_stage1(args: argparse.Namespace) -> int:
    project_dir = _project(args)
    state = record_stage1_decision(project_dir, reviewer=args.reviewer, note=args.note or "")
    if (project_dir / "storyboard" / "storyboard.json").is_file():
        write_storyboard_documents(project_dir)
    print(f"阶段 1 图片分镜已确认并记录：{state['status']}（确认人：{args.reviewer}）")
    print("尚未生成任何视频。阶段 2 已解锁：现在可以运行 precut render-preview --project <项目> 生成动态预演。")
    return 0


def cmd_reject(args: argparse.Namespace) -> int:
    return _record_cli(args, "rejected")


def cmd_export_final(args: argparse.Namespace) -> int:
    project_dir = _project(args)
    state = approval_state(project_dir)
    if not state.get("effective") or state.get("status") != "approved":
        raise PreCutError(
            f"确认门禁未放行（当前：{state.get('status')}：{state.get('reason') or '需要用户明确确认当前动态预演'}）。"
            "请先在检阅台完成最终确认，或由用户明确批准后运行 precut approve。"
        )
    record = state["record"]
    project = ensure_project(project_dir)
    library = load_library(project_dir)
    storyboard = load_storyboard(project_dir)
    status_path = project_dir / "final" / "job_status.json"
    output = Path(args.output).expanduser().resolve() if args.output else None
    write_json(
        status_path,
        {"job_id": f"cli-{now_iso()}", "status": "rendering", "started_at": now_iso(), "finished_at": None, "error": None, "revision": storyboard.get("revision")},
    )
    try:
        result = render_final(project_dir, output_path=output, approval=record)
    except Exception as exc:
        write_json(
            status_path,
            {
                "job_id": f"cli-{now_iso()}",
                "status": "failed",
                "started_at": now_iso(),
                "finished_at": now_iso(),
                "error": str(exc)[:4000],
                "revision": storyboard.get("revision"),
            },
        )
        raise
    write_json(
        status_path,
        {
            "job_id": f"cli-{now_iso()}",
            "status": "done",
            "started_at": now_iso(),
            "finished_at": now_iso(),
            "error": None,
            "revision": storyboard.get("revision"),
            "file": result.get("file"),
            "verification_ok": result.get("ok"),
            "sha256": result.get("sha256"),
            "duration": result.get("duration"),
        },
    )
    write_storyboard_documents(project_dir, approval_label="已确认 · 成片已生成")
    extract_shot_thumbs(project_dir, storyboard, library)
    print(f"最终成片自动剪辑完成并通过实测验收：{result['file']}")
    print(
        f"  {result['video']['width']}×{result['video']['height']} · {result['video']['avg_frame_rate']} fps · "
        f"{result['video']['bit_rate_kbps']} kb/s · {result['duration']:.3f}s"
    )
    print(f"  SHA-256：{result['sha256']}")
    print(f"  验收报告：{project_dir / 'final' / 'verification.json'}")
    return 0


def cmd_verify_final(args: argparse.Namespace) -> int:
    project_dir = _project(args)
    ensure_project(project_dir)
    if args.file:
        path = Path(args.file).expanduser().resolve()
    else:
        report = project_dir / "final" / "verification.json"
        if report.is_file():
            path = Path(read_json(report).get("file", ""))
        else:
            candidates = sorted((project_dir / "final").glob("*.mp4"))
            if not candidates:
                raise PreCutError("final/ 中没有可复核的成片。")
            path = candidates[-1]
    expected = None
    if (project_dir / "storyboard" / "storyboard.json").is_file():
        expected = float(load_storyboard(project_dir)["summary"]["total_duration"])
    project = ensure_project(project_dir)
    result = verify_final(path, expected_duration=expected, settings=validate_settings(project.get("settings") or {}))
    _print_json(result)
    return 0 if result["ok"] else 1


def cmd_status(args: argparse.Namespace) -> int:
    _print_json(status_summary(_project(args)))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="precut",
        description="PreCut — 文字脚本 → 自动检索素材 → 可编辑预剪分镜 → 最终确认 → 自动成片。",
    )
    parser.add_argument("--version", action="version", version=f"PreCut {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("doctor", help="检查 Python / Pillow / numpy 与 FFmpeg 环境")
    p.set_defaults(func=cmd_doctor)

    p = sub.add_parser("app", help="打开本地项目入口：自己选择素材文件夹 + 导入/粘贴脚本 → 新建成片前的图片分镜项目")
    p.add_argument("--projects-dir", help="项目保存目录（默认：用户文稿/PreCut Projects）")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--open", action="store_true", help="启动后自动打开默认浏览器")
    p.set_defaults(func=cmd_app)

    p = sub.add_parser("init", help="创建项目并（可选）扫描素材文件夹")
    p.add_argument("--project", required=True)
    p.add_argument("--source", help="本地素材文件夹（递归扫描视频）")
    p.add_argument("--name", help="项目名")
    p.add_argument("--aspect", default="16:9", choices=["16:9", "9:16", "1:1", "4:5", "4:3"])
    p.add_argument("--width", type=int)
    p.add_argument("--height", type=int)
    p.add_argument("--fps", type=int, default=30)
    p.add_argument("--bitrate", type=int, default=8000, help="最终视频码率 kb/s（默认 8000）")
    p.add_argument("--no-recursive", action="store_true")
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("scan", help="重新扫描项目素材文件夹，增量添加新素材并生成缩略图/接触表")
    p.add_argument("--project", required=True)
    p.add_argument("--source", help="新素材文件夹；省略时重扫项目已有文件夹")
    p.add_argument("--no-recursive", action="store_true")
    p.set_defaults(func=cmd_scan)

    p = sub.add_parser("annotate", help="合并视觉/AI/人工标注（标题、描述、标签、分段时间）到素材库")
    p.add_argument("--project", required=True)
    p.add_argument("--file", required=True)
    p.set_defaults(func=cmd_annotate)

    p = sub.add_parser("actions", help="阶段 1：把每条素材拆解成动作单元，留存静帧和剪辑点（不渲染视频）")
    p.add_argument("--project", required=True)
    p.add_argument("--min-action", type=float, default=DEFAULT_MIN_ACTION, help=f"自动拆解的最短动作时长（秒，默认 {DEFAULT_MIN_ACTION}）")
    p.add_argument("--max-action", type=float, default=DEFAULT_MAX_ACTION, help=f"自动拆解的最大动作时长（秒，默认 {DEFAULT_MAX_ACTION}）")
    p.add_argument("--analysis-fps", type=float, default=8.0, help="动作/边界分析采样帧率（默认 8）")
    p.add_argument("--min-visual-diff", type=float, default=DEFAULT_MIN_VISUAL_DIFF, help=f"相邻静帧的最小视觉差异 0–1，越大切得越少（默认 {DEFAULT_MIN_VISUAL_DIFF}）")
    p.set_defaults(func=cmd_actions)

    p = sub.add_parser("search", help="按动作库中的动作单元检索候选（带分数、理由和剪辑点）")
    p.add_argument("--project", required=True)
    p.add_argument("--query", required=True)
    p.add_argument("--target-duration", type=float, default=3.0)
    p.add_argument("--limit", type=int, default=10)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_search)

    p = sub.add_parser("search-online", help="检索在线素材（Archive.org / Wikimedia / Pexels）并可下载入库")
    p.add_argument("--project", required=True)
    p.add_argument("--query")
    p.add_argument("--from-script", action="store_true", help="按脚本每个镜头的关键词逐一检索")
    p.add_argument("--provider", default="archive", choices=["archive", "wikimedia", "pexels"])
    p.add_argument("--limit", type=int, default=5)
    p.add_argument("--download", type=int, default=0, help="下载数量；--from-script 时为每个镜头下载数")
    p.add_argument("--out", help="把候选元数据另存为 JSON")
    p.set_defaults(func=cmd_search_online)

    p = sub.add_parser("add-url", help="下载一个 http(s) 视频直链并入库（需要合法授权）")
    p.add_argument("--project", required=True)
    p.add_argument("--url", required=True)
    p.add_argument("--title")
    p.add_argument("--description")
    p.add_argument("--tags")
    p.add_argument("--page-url")
    p.add_argument("--license-name", default="请核实（用户提供链接）")
    p.set_defaults(func=cmd_add_url)

    p = sub.add_parser("script", help="把文字脚本拆解成镜头标的（显式标题/时长或自然段自动估算）")
    p.add_argument("--project", required=True)
    p.add_argument("--file")
    p.add_argument("--text")
    p.add_argument("--title")
    p.add_argument("--default-duration", type=float, help="未写时长时统一使用该秒数；省略则由字数估算")
    p.add_argument("--split-mode", default="auto", choices=["auto", "paragraph", "sentence", "line"])
    p.add_argument("--chars-per-second", type=float, default=4.2)
    p.set_defaults(func=cmd_script)

    p = sub.add_parser("match", help="阶段 1：按脚本与素材标注检索候选片段，生成可编辑的图片分镜预剪本（不渲染视频）")
    p.add_argument("--project", required=True)
    p.set_defaults(func=cmd_match)

    p = sub.add_parser("render-preview", help="阶段 2：仅在阶段 1 图片分镜确认后，按当前分镜渲染动态预演")
    p.add_argument("--project", required=True)
    p.set_defaults(func=cmd_render_preview)

    p = sub.add_parser("serve", help="启动仅本机可访问的可编辑预剪检阅台（阶段 1 图片分镜 → 阶段 2 动态预演 → 最终成片）")
    p.add_argument("--project", required=True)
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8765)
    p.set_defaults(func=cmd_serve)

    p = sub.add_parser("approve-stage1", help="阶段 1：记录用户看过图片分镜本后的明确确认；只解锁阶段 2，不生成视频")
    p.add_argument("--project", required=True)
    p.add_argument("--reviewer", required=True)
    p.add_argument("--note")
    p.set_defaults(func=cmd_approve_stage1)

    p = sub.add_parser("approve", help="最终确认：记录用户对当前动态预演的明确确认（需用户真实同意）")
    p.add_argument("--project", required=True)
    p.add_argument("--reviewer", required=True)
    p.add_argument("--note")
    p.set_defaults(func=cmd_approve)

    p = sub.add_parser("reject", help="记录用户退回意见（不触发生成成片）")
    p.add_argument("--project", required=True)
    p.add_argument("--reviewer", required=True)
    p.add_argument("--note")
    p.set_defaults(func=cmd_reject)

    p = sub.add_parser("export-final", help="仅在当前版本已确认后自动剪辑最终成片，并做 FFprobe 实测验收")
    p.add_argument("--project", required=True)
    p.add_argument("--output")
    p.set_defaults(func=cmd_export_final)

    p = sub.add_parser("verify-final", help="只读复核成片规格（宽高、帧率、编码、码率、时长、音频、faststart）")
    p.add_argument("--project", required=True)
    p.add_argument("--file")
    p.set_defaults(func=cmd_verify_final)

    p = sub.add_parser("status", help="查看素材、分镜、预览、确认与成片状态")
    p.add_argument("--project", required=True)
    p.set_defaults(func=cmd_status)
    return parser


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except PreCutError as exc:
        print(f"PreCutError: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\n已停止。", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
