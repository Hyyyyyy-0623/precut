from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from .media import library_for_ui, validate_settings
from .matching import recompute_timeline
from .util import (
    PreCutError,
    ensure_project,
    load_library,
    now_iso,
    read_json,
    sha256_file,
    write_json,
)


def _storyboard_path(project_dir: Path) -> Path:
    return Path(project_dir) / "storyboard" / "storyboard.json"


def current_storyboard_sha(project_dir: Path) -> str | None:
    path = _storyboard_path(project_dir)
    return sha256_file(path) if path.is_file() else None


def load_manifest(project_dir: Path) -> dict[str, Any] | None:
    path = Path(project_dir) / "review" / "review_manifest.json"
    return read_json(path) if path.is_file() else None


def _stage1_path(project_dir: Path) -> Path:
    return Path(project_dir) / "stage1_approval.json"


def stage1_approval_state(project_dir: Path) -> dict[str, Any]:
    """Confirmation of stage 1 (the image-only storyboard)."""
    project_dir = Path(project_dir).resolve()
    sb_path = _storyboard_path(project_dir)
    record_path = _stage1_path(project_dir)
    if not sb_path.is_file():
        return {"status": "missing", "effective": False, "record": None, "reason": "尚未生成图片分镜"}
    if not record_path.is_file():
        return {"status": "pending", "effective": False, "record": None, "reason": "阶段 1 图片分镜尚未确认"}
    record = read_json(record_path)
    if record.get("decision") != "approved":
        return {
            "status": "rejected",
            "effective": False,
            "record": record,
            "reason": "阶段 1 图片分镜被退回，需要修改后重新确认",
        }
    current_sha = current_storyboard_sha(project_dir)
    if record.get("storyboard_sha256") != current_sha:
        return {
            "status": "stale",
            "effective": False,
            "record": record,
            "reason": "图片分镜在确认后有修改，需要重新审阅并确认阶段 1",
        }
    return {
        "status": "approved",
        "effective": True,
        "record": record,
        "receipt_sha256": sha256_file(record_path),
    }


def record_stage1_decision(project_dir: Path, *, reviewer: str, note: str = "") -> dict[str, Any]:
    """Record the user's explicit confirmation of the image-only storyboard.

    This does not render anything. It only unlocks stage 2 (generating an
    animatic preview) after the user has actually reviewed the image board.
    """
    project_dir = Path(project_dir).resolve()
    project = ensure_project(project_dir)
    reviewer = str(reviewer or "").strip()
    note = str(note or "").strip()
    if not reviewer:
        raise PreCutError("请填写图片分镜确认人/审阅人。")
    if len(reviewer) > 80:
        raise PreCutError("确认人名称不能超过 80 个字符。")
    if len(note) > 1000:
        raise PreCutError("确认说明不能超过 1000 个字符。")
    sb_path = _storyboard_path(project_dir)
    if not sb_path.is_file():
        raise PreCutError("尚未生成图片分镜，无法确认阶段 1。")
    storyboard = read_json(sb_path)
    record = {
        "schema_version": 1,
        "tool": "PreCut",
        "stage": "image_storyboard",
        "project": project.get("name"),
        "title": storyboard.get("title"),
        "decision": "approved",
        "reviewer": reviewer,
        "note": note,
        "decided_at": now_iso(),
        "storyboard_sha256": sha256_file(sb_path),
        "storyboard_revision": storyboard.get("revision"),
        "output_kind": "images_only",
    }
    write_json(_stage1_path(project_dir), record)
    write_json(project_dir / "review" / "stage1_decision.json", record)
    return stage1_approval_state(project_dir)


def preview_dirty(project_dir: Path) -> tuple[bool, str | None]:
    project_dir = Path(project_dir).resolve()
    s1 = stage1_approval_state(project_dir)
    if not s1.get("effective"):
        return True, s1.get("reason") or "阶段 1 图片分镜尚未确认"
    manifest = load_manifest(project_dir)
    if manifest is None:
        return True, "图片分镜已确认，尚未生成阶段 2 动态预演"
    preview = project_dir / "review" / "animatic.mp4"
    if not preview.is_file():
        return True, "阶段 2 动态预演文件不存在"
    if manifest.get("stage1_sha256") != s1.get("receipt_sha256"):
        return True, "图片分镜确认已更新，需要重新生成阶段 2 动态预演"
    if manifest.get("storyboard_sha256") != current_storyboard_sha(project_dir):
        return True, "分镜在动态预演生成后有修改，需要重新确认阶段 1 并生成动态预演"
    if manifest.get("preview_sha256") != sha256_file(preview):
        return True, "动态预演文件已变化，需要重新生成"
    return False, None


def approval_state(project_dir: Path) -> dict[str, Any]:
    project_dir = Path(project_dir).resolve()
    record_path = project_dir / "approval.json"
    if not record_path.is_file():
        manifest = load_manifest(project_dir)
        dirty, reason = preview_dirty(project_dir)
        if manifest is None:
            return {"status": "preview_missing", "effective": False, "record": None, "reason": "尚未生成阶段 2 动态预演"}
        if dirty:
            return {"status": "stale", "effective": False, "record": None, "reason": reason}
        return {"status": "pending", "effective": False, "record": None}
    record = read_json(record_path)
    manifest = load_manifest(project_dir)
    if manifest is None:
        return {"status": "stale", "effective": False, "record": record, "reason": "缺少 review_manifest.json"}
    preview_path = project_dir / "review" / "animatic.mp4"
    sb_path = _storyboard_path(project_dir)
    if not preview_path.is_file() or not sb_path.is_file():
        return {"status": "stale", "effective": False, "record": record, "reason": "分镜或动态预演文件缺失"}
    if record.get("storyboard_sha256") != manifest.get("storyboard_sha256") or record.get("preview_sha256") != manifest.get("preview_sha256"):
        return {"status": "stale", "effective": False, "record": record, "reason": "审核结论绑定的版本与当前预览清单不一致"}
    if sha256_file(sb_path) != manifest.get("storyboard_sha256"):
        return {"status": "stale", "effective": False, "record": record, "reason": "分镜已修改，原确认自动失效"}
    if sha256_file(preview_path) != manifest.get("preview_sha256"):
        return {"status": "stale", "effective": False, "record": record, "reason": "动态预演在确认后发生变化，原确认失效"}
    if record.get("manifest_sha256") != sha256_file(project_dir / "review" / "review_manifest.json"):
        return {"status": "stale", "effective": False, "record": record, "reason": "预剪清单发生变化，原确认失效"}
    if record.get("decision") == "approved":
        s1 = stage1_approval_state(project_dir)
        if not s1.get("effective"):
            return {"status": "stale", "effective": False, "record": record, "reason": s1.get("reason") or "阶段 1 图片分镜确认缺失或已失效"}
        if manifest.get("stage1_sha256") != s1.get("receipt_sha256") or record.get("stage1_sha256") != s1.get("receipt_sha256"):
            return {"status": "stale", "effective": False, "record": record, "reason": "图片分镜确认已变化，原动态预演与最终确认失效"}
        return {"status": "approved", "effective": True, "record": record}
    if record.get("decision") == "rejected":
        return {"status": "rejected", "effective": True, "record": record}
    return {"status": "stale", "effective": False, "record": record, "reason": "审核结论无效"}


def record_decision(project_dir: Path, *, decision: str, reviewer: str, note: str = "") -> dict[str, Any]:
    project_dir = Path(project_dir).resolve()
    project = ensure_project(project_dir)
    if decision not in {"approved", "rejected"}:
        raise PreCutError("审核结论必须是 approved 或 rejected。")
    reviewer = str(reviewer or "").strip()
    note = str(note or "").strip()
    if not reviewer:
        raise PreCutError("请填写确认人/审阅人。")
    if len(reviewer) > 80:
        raise PreCutError("确认人名称不能超过 80 个字符。")
    if len(note) > 1000:
        raise PreCutError("确认说明不能超过 1000 个字符。")
    s1 = stage1_approval_state(project_dir)
    if not s1.get("effective"):
        raise PreCutError("请先完成阶段 1：确认当前图片分镜，再进入阶段 2 动态预演与最终确认。")
    manifest_path = project_dir / "review" / "review_manifest.json"
    if not manifest_path.is_file():
        raise PreCutError("还没有可确认的动态预演。请先完成阶段 1，并在阶段 2 点击「生成动态预演」。")
    manifest = read_json(manifest_path)
    if manifest.get("stage1_sha256") != s1.get("receipt_sha256"):
        raise PreCutError("动态预演与当前图片分镜确认不一致。请重新生成阶段 2 动态预演，再最终确认。")
    sb_path = _storyboard_path(project_dir)
    preview_path = project_dir / "review" / "animatic.mp4"
    if not sb_path.is_file() or not preview_path.is_file():
        raise PreCutError("分镜或动态预演文件缺失。请重新生成阶段 2 动态预演。")
    if sha256_file(sb_path) != manifest.get("storyboard_sha256"):
        raise PreCutError("分镜与当前动态预演版本不一致。请先生成新的阶段 2 动态预演，再确认。")
    if sha256_file(preview_path) != manifest.get("preview_sha256"):
        raise PreCutError("动态预演文件与 review_manifest.json 不一致。请重新生成阶段 2 动态预演。")
    record = {
        "schema_version": 1,
        "tool": "PreCut",
        "project": project.get("name"),
        "title": manifest.get("title"),
        "decision": decision,
        "reviewer": reviewer,
        "note": note,
        "decided_at": now_iso(),
        "storyboard_sha256": manifest["storyboard_sha256"],
        "preview_sha256": manifest["preview_sha256"],
        "manifest_sha256": sha256_file(manifest_path),
        "stage1_sha256": s1["receipt_sha256"],
        "storyboard_revision": manifest.get("storyboard_revision"),
        "requested_output": manifest.get("target_output"),
    }
    write_json(project_dir / "approval.json", record)
    write_json(project_dir / "review" / "decision.json", record)
    return approval_state(project_dir)


def publish_review(project_dir: Path, preview_info: dict[str, Any]) -> dict[str, Any]:
    project_dir = Path(project_dir).resolve()
    project = ensure_project(project_dir)
    s1 = stage1_approval_state(project_dir)
    if not s1.get("effective"):
        raise PreCutError("请先完成并确认阶段 1 图片分镜，再发布阶段 2 动态预演。")
    settings = validate_settings(project.get("settings") or {})
    sb_path = _storyboard_path(project_dir)
    preview_path = project_dir / "review" / "animatic.mp4"
    poster_path = project_dir / "review" / "poster.jpg"
    if not sb_path.is_file() or not preview_path.is_file():
        raise PreCutError("分镜或动态预演不存在，无法发布审核清单。")
    storyboard = read_json(sb_path)
    manifest = {
        "schema_version": 1,
        "tool": "PreCut",
        "title": storyboard.get("title", project.get("name", "PreCut")),
        "published_at": now_iso(),
        "storyboard_sha256": sha256_file(sb_path),
        "stage1_sha256": s1["receipt_sha256"],
        "preview_sha256": sha256_file(preview_path),
        "poster_sha256": sha256_file(poster_path) if poster_path.is_file() else None,
        "manifest_sha256": None,  # filled by approval binding, not self-referential
        "storyboard_revision": storyboard.get("revision"),
        "preview": {
            "file": "animatic.mp4",
            "width": preview_info.get("width"),
            "height": preview_info.get("height"),
            "fps": preview_info.get("fps"),
            "bytes": preview_path.stat().st_size,
            "duration": storyboard.get("summary", {}).get("total_duration"),
        },
        "target_output": settings,
        "summary": storyboard.get("summary"),
        "approval_required": True,
    }
    manifest.pop("manifest_sha256", None)
    write_json(project_dir / "review" / "review_manifest.json", manifest)
    write_json(
        project_dir / "review" / "review_data.json",
        {
            "title": manifest["title"],
            "manifest": manifest,
            "storyboard": storyboard,
            "approval": approval_state(project_dir),
        },
    )
    return manifest


def read_final_status(project_dir: Path) -> dict[str, Any]:
    path = Path(project_dir) / "final" / "job_status.json"
    if not path.is_file():
        return {"status": "none"}
    try:
        return read_json(path)
    except PreCutError:
        return {"status": "none"}


def _output_urls(
    project_dir: Path,
    manifest: dict[str, Any] | None,
    dirty: bool,
    stage1: dict[str, Any] | None = None,
) -> dict[str, Any]:
    project_dir = Path(project_dir).resolve()
    outputs: dict[str, Any] = {
        "storyboard_doc": "/storyboard.html",
        "storyboard_image": "/storyboard-image.png",
        "storyboard_csv": "/download/storyboard.csv",
        "storyboard_md": "/download/storyboard.md",
        "subtitles_srt": "/download/subtitles.srt",
    }
    if (project_dir / "actions" / "action_bank.html").is_file():
        outputs["action_bank"] = "/actions/action_bank.html"
        outputs["action_bank_csv"] = "/download/action_bank.csv"
    stage1_ok = bool(stage1 and stage1.get("effective"))
    stage1_matches_manifest = bool(
        manifest and stage1 and stage1_ok and manifest.get("stage1_sha256") == stage1.get("receipt_sha256")
    )
    # Never expose an old/legacy animatic before stage 1 has been confirmed.
    if manifest and evidence_preview_exists(project_dir) and stage1_matches_manifest:
        v = manifest.get("preview_sha256", "")[:12]
        outputs["preview_url"] = f"/review/animatic.mp4?v={v}"
        outputs["poster_url"] = f"/review/poster.jpg?v={v}"
    verification = project_dir / "final" / "verification.json"
    if verification.is_file():
        data = read_json(verification)
        file_path = Path(data.get("file", ""))
        if file_path.is_file() and file_path.parent == project_dir / "final":
            outputs["final_url"] = f"/final/{file_path.name}?v={data.get('sha256', '')[:12]}"
            outputs["final_report"] = "/download/final_report.md"
            outputs["verification_json"] = "/download/verification.json"
    return outputs


def actions_for_ui(project_dir: Path) -> dict[str, Any]:
    """Compact action-bank payload for the local review UI (with still URLs)."""
    path = Path(project_dir) / "actions" / "action_bank.json"
    if not path.is_file():
        return {"total_actions": 0, "labeled_action_count": 0, "generated_at": None, "actions": [], "clips": [], "warnings": []}
    try:
        bank = read_json(path)
    except Exception:
        return {"total_actions": 0, "labeled_action_count": 0, "generated_at": None, "actions": [], "clips": [], "warnings": []}
    actions = []
    for action in bank.get("actions", []):
        aid = action.get("id")
        item = dict(action)
        if aid:
            item["still_url"] = f"/actions/still/{aid}"
            if action.get("strip"):
                item["strip_url"] = f"/actions/strip/{aid}"
            if action.get("still_start"):
                item["still_start_url"] = f"/actions/start/{aid}"
            if action.get("still_end"):
                item["still_end_url"] = f"/actions/end/{aid}"
        actions.append(item)
    return {
        "total_actions": bank.get("total_actions", len(actions)),
        "labeled_action_count": bank.get("labeled_action_count", 0),
        "generated_at": bank.get("generated_at"),
        "settings": bank.get("settings"),
        "clips": bank.get("clips", []),
        "warnings": bank.get("warnings", []),
        "actions": actions,
    }


def evidence_preview_exists(project_dir: Path) -> bool:
    return (Path(project_dir) / "review" / "animatic.mp4").is_file()


def project_state(project_dir: Path) -> dict[str, Any]:
    project_dir = Path(project_dir).resolve()
    project = ensure_project(project_dir)
    settings = validate_settings(project.get("settings") or {})
    library = load_library(project_dir)
    sb_path = _storyboard_path(project_dir)
    storyboard = read_json(sb_path) if sb_path.is_file() else None
    script = read_json(project_dir / "script.json") if (project_dir / "script.json").is_file() else None
    manifest = load_manifest(project_dir)
    stage1 = stage1_approval_state(project_dir)
    dirty, dirty_reason = preview_dirty(project_dir)
    approval = approval_state(project_dir)
    if storyboard is not None:
        # Derived fields are cheap; keep timeline consistent even if a file
        # was hand-edited outside the CLI.
        storyboard = recompute_timeline(storyboard, library, settings)
        for shot in storyboard.get("shots", []):
            thumb = project_dir / "review" / "thumbs" / f"{shot['id']}.jpg"
            if thumb.is_file():
                shot["thumb_url"] = f"/review/thumbs/{shot['id']}.jpg?r={storyboard.get('revision')}"
            else:
                shot["thumb_url"] = f"/media/thumb/{shot['source_id']}"
    clips = library_for_ui(project_dir, library)
    verification = None
    verification_path = project_dir / "final" / "verification.json"
    if verification_path.is_file():
        verification = read_json(verification_path)
    final_status = read_final_status(project_dir)
    latest_revision = storyboard.get("revision") if storyboard else None
    if storyboard is None:
        current_stage = 0
    elif approval.get("status") == "approved" and approval.get("effective"):
        current_stage = 3
    elif stage1.get("effective"):
        current_stage = 2
    else:
        current_stage = 1
    return {
        "project": {
            "name": project.get("name"),
            "created_at": project.get("created_at"),
            "source_dirs": project.get("source_dirs", []),
            "settings": settings,
            "revision": project.get("revision", 0),
        },
        "script": script,
        "storyboard": storyboard,
        "library": {"clips": clips, "updated_at": library.get("updated_at"), "scan_errors": library.get("scan_errors", [])},
        "manifest": manifest,
        "stage1": stage1,
        "actions": actions_for_ui(project_dir),
        "approval": approval,
        "dirty": dirty,
        "dirty_reason": dirty_reason,
        "final": verification,
        "final_status": final_status,
        "outputs": _output_urls(project_dir, manifest, dirty, stage1),
        "latest_revision": latest_revision,
        "current_stage": current_stage,
    }


def status_summary(project_dir: Path) -> dict[str, Any]:
    project_dir = Path(project_dir).resolve()
    project = ensure_project(project_dir)
    library = load_library(project_dir)
    state = project_state(project_dir)
    summary: dict[str, Any] = {
        "project": project.get("name"),
        "project_dir": str(project_dir),
        "clips": len(library.get("clips", [])),
        "library_seconds": round(sum(float(c.get("duration", 0.0)) for c in library.get("clips", [])), 3),
        "has_script": state["script"] is not None,
        "has_storyboard": state["storyboard"] is not None,
        "dirty_preview": state["dirty"],
        "dirty_reason": state["dirty_reason"],
        "approval": state["approval"],
        "stage1": state["stage1"],
        "actions": {
            "total": state["actions"].get("total_actions", 0),
            "labeled": state["actions"].get("labeled_action_count", 0),
        },
        "current_stage": state.get("current_stage", 0),
        "outputs": state["outputs"],
        "final_status": state["final_status"],
    }
    if state["storyboard"]:
        summary["storyboard"] = {
            "revision": state["storyboard"].get("revision"),
            "summary": state["storyboard"].get("summary"),
            "warnings": state["storyboard"].get("warnings", []),
        }
    if state["final"]:
        summary["final"] = {
            "ok": state["final"].get("ok"),
            "file": state["final"].get("file"),
            "duration": state["final"].get("duration"),
            "sha256": state["final"].get("sha256"),
        }
    return summary
