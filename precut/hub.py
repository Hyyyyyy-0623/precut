from __future__ import annotations

import json
import mimetypes
import os
import re
import shutil
import string
import threading
import time
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .actions import build_action_bank
from .docgen import write_storyboard_documents
from .matching import write_initial_storyboard
from .media import (
    DEFAULT_SETTINGS,
    VIDEO_EXTENSIONS,
    annotate_library,
    discover_media,
    init_project,
    load_library,
    scan_source,
    validate_settings,
)
from .render import extract_shot_thumbs
from .review import approval_state, preview_dirty, project_state, stage1_approval_state
from .scriptparse import load_script_file, write_script
from .util import (
    PreCutError,
    ensure_project,
    now_iso,
    read_json,
    slug,
    stamp,
    write_json,
    write_text,
)
from .web import build_ui_server


ASPECTS: dict[str, tuple[int, int]] = {
    "16:9": (1920, 1080),
    "9:16": (1080, 1920),
    "1:1": (1080, 1080),
    "4:5": (1080, 1350),
    "4:3": (1440, 1080),
}


def _ui_dir() -> Path:
    return Path(__file__).resolve().parent / "ui_hub"


def _loopback(host: str) -> bool:
    return host in {"127.0.0.1", "localhost", "::1"}


def _normalise_dir_text(text: str) -> str:
    value = str(text or "").strip().strip('"').strip("'")
    if value.startswith("~"):
        value = str(Path.home()) + value[1:]
    if os.name == "nt" and re.fullmatch(r"[A-Za-z]:", value):
        value += "\\"
    return value


def hub_roots(projects_root: Path | None = None) -> list[dict[str, str]]:
    candidates: list[tuple[str, str, Path | None]] = [
        ("主目录", "home", Path.home()),
        ("文稿", "documents", Path.home() / "Documents"),
        ("桌面", "desktop", Path.home() / "Desktop"),
        ("下载", "downloads", Path.home() / "Downloads"),
    ]
    if projects_root:
        candidates.append(("项目目录", "projects", Path(projects_root)))
    result: list[dict[str, str]] = []
    seen: set[str] = set()
    for label, key, path in candidates:
        if path is None:
            continue
        try:
            full = str(path.expanduser().resolve())
        except OSError:
            continue
        if Path(full).is_dir() and full.casefold() not in seen:
            result.append({"label": label, "key": key, "path": full})
            seen.add(full.casefold())
    if os.name == "nt":
        for letter in string.ascii_uppercase:
            drive = Path(f"{letter}:\\")
            if drive.exists():
                text = str(drive)
                if text.casefold() not in seen:
                    result.append({"label": f"{letter}:\\", "key": "drive", "path": text})
                    seen.add(text.casefold())
    else:
        root = Path("/")
        if str(root).casefold() not in seen:
            result.append({"label": "/", "key": "root", "path": str(root)})
    return result


def list_directories(path_value: str, *, projects_root: Path | None = None) -> dict[str, Any]:
    """Read-only server-side directory picker feed (loopback only)."""
    text = _normalise_dir_text(path_value)
    if not text:
        root = hub_roots(projects_root)
        return {
            "path": "",
            "parent": None,
            "directories": [{"name": r["label"], "path": r["path"], "count": 0} for r in root],
            "direct_video_count": 0,
            "home": str(Path.home()),
            "roots": root,
        }
    path = Path(text).expanduser()
    try:
        path = path.resolve()
    except OSError:
        raise PreCutError(f"无法解析这个文件夹路径：{text}")
    if not path.exists():
        raise PreCutError(f"文件夹不存在：{path}")
    if not path.is_dir():
        raise PreCutError(f"这不是文件夹：{path}")
    directories: list[dict[str, Any]] = []
    video_count = 0
    try:
        entries = list(os.scandir(path))
    except PermissionError as exc:
        raise PreCutError(f"没有权限读取此文件夹：{path}") from exc
    except OSError as exc:
        raise PreCutError(f"无法读取此文件夹：{path}：{exc}") from exc
    for entry in sorted(entries, key=lambda item: item.name.casefold()):
        if entry.name.startswith(".") or entry.name.startswith("$") or entry.name.lower() in {"system volume information", "__macosx"}:
            continue
        try:
            is_dir = entry.is_dir()
        except OSError:
            continue
        if is_dir:
            directories.append({"name": entry.name, "path": str(Path(entry.path))})
        elif Path(entry.name).suffix.lower() in VIDEO_EXTENSIONS:
            video_count += 1
    truncated = len(directories) > 500
    return {
        "path": str(path),
        "parent": str(path.parent) if path.parent != path else None,
        "directories": directories[:500],
        "direct_video_count": video_count,
        "truncated": truncated,
        "roots": hub_roots(projects_root),
    }


def _settings_from_payload(payload: dict[str, Any]) -> dict[str, Any]:
    nested = payload.get("settings") if isinstance(payload.get("settings"), dict) else {}
    aspect = str(payload.get("aspect") or nested.get("aspect") or "16:9")
    if aspect not in ASPECTS:
        raise PreCutError("画幅仅支持 16:9 / 9:16 / 1:1 / 4:5 / 4:3。")
    width_default, height_default = ASPECTS[aspect]
    settings = dict(DEFAULT_SETTINGS)
    try:
        fps = int(payload.get("fps") or nested.get("fps") or 30)
        bitrate = int(payload.get("bitrate") or payload.get("video_bitrate_kbps") or nested.get("bitrate") or nested.get("video_bitrate_kbps") or 8000)
        width = int(payload.get("width") or nested.get("width") or width_default)
        height = int(payload.get("height") or nested.get("height") or height_default)
    except (TypeError, ValueError) as exc:
        raise PreCutError("输出设置中的 fps / 码率 / 宽高必须是整数。") from exc
    settings.update({"width": width, "height": height, "fps": fps, "video_bitrate_kbps": bitrate})
    return validate_settings(settings)


def _unique_project_dir(projects_root: Path, name: str) -> Path:
    base = f"{stamp()}-{slug(name)}"
    candidate = projects_root / base
    counter = 2
    while candidate.exists():
        candidate = projects_root / f"{base}-{counter}"
        counter += 1
    return candidate


def create_hub_project(projects_root: Path, payload: dict[str, Any]) -> dict[str, Any]:
    """Create a stage-1-only project from a folder + script.

    This function deliberately never calls any video renderer. It returns a
    project whose only media deliverable is the image storyboard book.
    """
    projects_root = Path(projects_root).expanduser().resolve()
    projects_root.mkdir(parents=True, exist_ok=True)
    source_text = _normalise_dir_text(str(payload.get("source") or ""))
    if not source_text:
        raise PreCutError("请先选择素材文件夹。")
    source = Path(source_text).expanduser()
    try:
        source = source.resolve()
    except OSError as exc:
        raise PreCutError(f"无法解析素材文件夹：{source_text}") from exc
    if not source.is_dir():
        raise PreCutError(f"素材文件夹不存在或不是文件夹：{source}")
    recursive = bool(payload.get("recursive", True))
    candidates = discover_media(source, recursive=recursive, exclude=projects_root)
    if not candidates:
        hint = "（当前为不包含子文件夹）" if not recursive else ""
        raise PreCutError(f"这个文件夹里没有找到支持的视频文件{hint}：{source}")
    script_value = payload.get("script")
    if script_value is None and payload.get("script_file"):
        script_value = load_script_file(Path(str(payload["script_file"])))
    script_value = str(script_value or "").strip()
    if not script_value:
        raise PreCutError("请贴入或导入文字脚本。")
    name = str(payload.get("name") or "").strip() or source.name or "PreCut 项目"
    title = str(payload.get("title") or "").strip() or None
    settings = _settings_from_payload(payload)
    annotations = payload.get("annotations")
    if annotations is not None and not isinstance(annotations, (dict, list)):
        raise PreCutError("素材标注数据必须是 JSON 对象或数组。")
    project_dir = _unique_project_dir(projects_root, name)
    # _unique_project_dir guarantees a fresh path; if anything below fails we
    # clean up only this new directory and never touch existing projects.
    created = True
    try:
        init_project(project_dir, source_dir=None, name=name, settings=settings, recursive=recursive)
        progress_path = project_dir / "stage1_build.json"
        started_at = now_iso()
        write_json(
            progress_path,
            {"status": "building", "step": "scanning", "started_at": started_at, "updated_at": started_at,
             "clips_total": len(candidates), "clips_done": 0},
        )
        # Scan separately so the hub can show a real "preparing" state from
        # the very first clip; a long 4K folder is not an error.
        scan_source(project_dir, source, recursive=recursive, progress_path=progress_path)
        if annotations is not None:
            annotate_library(project_dir, annotations)
        write_json(
            progress_path,
            {"status": "building", "step": "actions", "started_at": started_at, "updated_at": now_iso(),
             "clips_total": len(candidates), "clips_done": len(candidates)},
        )
        # Stage 1 is action-based: split every clip into action units, save
        # start/peak/end stills and cut points, then match script shots against
        # those actions. This step is image-only and never invokes a renderer.
        action_bank = build_action_bank(project_dir)
        script = write_script(project_dir, script_value, title=title, split_mode="auto")
        write_json(
            progress_path,
            {"status": "building", "step": "writing", "started_at": started_at, "updated_at": now_iso(),
             "clips_total": len(candidates), "clips_done": len(candidates)},
        )
        storyboard = write_initial_storyboard(project_dir)
        library = load_library(project_dir)
        extract_shot_thumbs(project_dir, storyboard, library)
        write_storyboard_documents(project_dir)
        try:
            progress_path.unlink()
        except OSError:
            pass
    except Exception:
        if created and project_dir.exists():
            try:
                resolved_root = projects_root.resolve()
                candidate_path = project_dir.resolve()
                if candidate_path.parent == resolved_root:
                    shutil.rmtree(candidate_path, ignore_errors=True)
            except OSError:
                pass
        raise
    return {
        "project_dir": str(project_dir),
        "project_id": project_dir.name,
        "name": name,
        "title": storyboard.get("title") or script.get("title") or name,
        "script_title": script.get("title"),
        "shot_count": storyboard.get("summary", {}).get("shot_count", 0),
        "clip_count": len(library.get("clips", [])),
        "action_count": action_bank.get("total_actions", 0),
        "source_dir": str(source),
        "source_video_candidates": len(candidates),
        "output_kind": "images_only",
        "state": project_state(project_dir),
    }


def _build_progress_for_project(project_dir: Path) -> dict[str, Any] | None:
    """Return live progress for a hub-created stage-1 build, if it is still running."""
    now = time.time()
    action_progress = project_dir / "actions" / "build_progress.json"
    if action_progress.is_file():
        try:
            data = read_json(action_progress)
            fresh = now - action_progress.stat().st_mtime <= 180
        except Exception:
            data, fresh = {}, False
        if fresh and data.get("status") == "building":
            total = max(0, int(data.get("clips_total") or 0))
            done = max(0, min(total, int(data.get("clips_done") or 0))) if total else 0
            percent = int(round(100 * done / total)) if total else 0
            return {
                "phase": "actions", "label": "正在拆解动作", "percent": min(99, percent),
                "clips_done": done, "clips_total": total, "actions_done": int(data.get("actions_done") or 0),
                "current_clip": data.get("current_clip") or "",
                "message": f"正在拆解动作 · {done}/{total or '?'} 条素材",
                "updated_at": data.get("updated_at"),
            }
    top_progress = project_dir / "stage1_build.json"
    if top_progress.is_file():
        try:
            data = read_json(top_progress)
            fresh = now - top_progress.stat().st_mtime <= 300
        except Exception:
            data, fresh = {}, False
        if fresh and data.get("status") == "building":
            step = str(data.get("step") or "")
            total = max(0, int(data.get("clips_total") or 0))
            done = max(0, int(data.get("clips_done") or 0))
            if step == "scanning":
                # scan_source writes heartbeat counts; the fallback counts
                # material folders for older scan progress markers.
                if done == 0 and (project_dir / "materials").is_dir():
                    done = sum(1 for p in (project_dir / "materials").iterdir() if p.is_dir() and p.name.startswith("M"))
                label = "正在扫描素材"
                percent = int(round(100 * done / total)) if total else 0
            elif step == "writing":
                label = "正在生成图片分镜"
                percent = 99
            else:
                label = "正在拆解动作"
                percent = int(round(100 * done / total)) if total else 0
            message = f"{label} · {done}/{total} 条素材" if total else label
            return {
                "phase": "scanning" if step == "scanning" else ("writing" if step == "writing" else "actions"),
                "label": label, "percent": min(99, percent), "clips_done": done, "clips_total": total,
                "actions_done": 0, "message": message, "updated_at": data.get("updated_at"),
            }
    return None


def _summary_of_project(project_dir: Path, *, project_id: str | None = None) -> dict[str, Any]:
    project = ensure_project(project_dir)
    library = load_library(project_dir)
    script_path = project_dir / "script.json"
    script = read_json(script_path) if script_path.is_file() else None
    storyboard_path = project_dir / "storyboard" / "storyboard.json"
    storyboard = read_json(storyboard_path) if storyboard_path.is_file() else None
    s1 = stage1_approval_state(project_dir)
    approval = approval_state(project_dir)
    dirty, _ = preview_dirty(project_dir)
    if storyboard is None:
        current_stage = 0
        stage_label = "待匹配"
    elif approval.get("status") == "approved" and approval.get("effective"):
        current_stage = 3
        stage_label = "阶段 3 · 已确认，成片处理中"
        verification_path = project_dir / "final" / "verification.json"
        job_path = project_dir / "final" / "job_status.json"
        if verification_path.is_file():
            verification = read_json(verification_path)
            if verification.get("ok") and Path(verification.get("file", "")).is_file():
                stage_label = "阶段 3 · 成片已通过验收"
        elif job_path.is_file():
            job = read_json(job_path)
            if job.get("status") == "failed":
                stage_label = "阶段 3 · 自动剪辑失败"
    elif s1.get("effective"):
        current_stage = 2
        preview_ok = not dirty and (project_dir / "review" / "animatic.mp4").is_file()
        stage_label = "阶段 2 · 动态预演待最终确认" if preview_ok else "阶段 2 · 待生成动态预演"
    else:
        current_stage = 1
        stage_label = "阶段 1 · 图片分镜需重新确认" if s1.get("status") == "stale" else "阶段 1 · 图片分镜待确认"
    thumbnail_rel: str | None = None
    thumb1 = project_dir / "review" / "thumbs" / "S001.jpg"
    if thumb1.is_file():
        thumbnail_rel = "review/thumbs/S001.jpg"
    elif library.get("clips"):
        candidate = project_dir / "materials" / library["clips"][0]["id"] / "thumb.jpg"
        if candidate.is_file():
            thumbnail_rel = f"materials/{library['clips'][0]['id']}/thumb.jpg"
    pid = project_id or project_dir.name
    can_open = storyboard is not None
    build_state = "ready" if can_open else "incomplete"
    build_progress: dict[str, Any] | None = None
    open_hint: str | None = None
    if not can_open:
        build_progress = _build_progress_for_project(project_dir)
        if build_progress:
            build_state = "building"
            current_stage = 0
            stage_label = f"准备中 · {build_progress['message']}"
            open_hint = f"项目还在准备中（{build_progress['message']}）。完成后入口会自动刷新出「打开项目」。"
        else:
            stage_label = "准备未完成 · 暂无图片分镜"
            open_hint = "这个项目还没有可打开的图片分镜，可能此前的生成过程被中断。请保持 precut app 运行并刷新；若仍未恢复，在终端运行 precut match --project <项目目录>。"
    thumb_mtime = 0
    if thumbnail_rel:
        try:
            thumb_mtime = int((project_dir / thumbnail_rel).stat().st_mtime)
        except OSError:
            pass
    return {
        "id": pid,
        "name": project.get("name") or project_dir.name,
        "title": (storyboard or {}).get("title") or (script or {}).get("title") or project.get("name") or project_dir.name,
        "created_at": project.get("created_at"),
        "updated_at": (storyboard or {}).get("updated_at") or project.get("updated_at") or now_iso(),
        "clip_count": len(library.get("clips", [])),
        "action_count": sum(int(c.get("action_count") or 0) for c in library.get("clips", [])),
        "shot_count": ((storyboard or {}).get("summary") or {}).get("shot_count", 0),
        "duration": ((storyboard or {}).get("summary") or {}).get("total_duration", 0),
        "current_stage": current_stage,
        "stage_label": stage_label,
        "can_open": can_open,
        "build_state": build_state,
        "build_progress": build_progress,
        "open_hint": open_hint,
        "stage1_status": s1.get("status"),
        "stage1_effective": bool(s1.get("effective")),
        "final_approved": bool(approval.get("effective") and approval.get("status") == "approved"),
        "final_ok": bool((read_json(project_dir / "final" / "verification.json").get("ok") if (project_dir / "final" / "verification.json").is_file() else False)),
        "thumbnail_url": f"/api/projects/{urllib.parse.quote(pid)}/thumb?t={thumb_mtime}" if thumbnail_rel else None,
    }


def list_hub_projects(projects_root: Path) -> list[dict[str, Any]]:
    projects_root = Path(projects_root).expanduser().resolve()
    if not projects_root.is_dir():
        return []
    result: list[dict[str, Any]] = []
    try:
        entries = list(os.scandir(projects_root))
    except OSError:
        return []
    for entry in entries:
        if not entry.is_dir(follow_symlinks=False):
            continue
        project_dir = Path(entry.path)
        if not (project_dir / "project.json").is_file():
            continue
        try:
            result.append(_summary_of_project(project_dir, project_id=entry.name))
        except Exception:
            continue
    result.sort(key=lambda item: str(item.get("updated_at") or item.get("created_at") or ""), reverse=True)
    return result


def _project_dir_from_id(projects_root: Path, project_id: str) -> Path:
    raw = urllib.parse.unquote(str(project_id or ""))
    if not raw or "/" in raw or "\\" in raw or raw in {".", ".."}:
        raise PreCutError("无效的项目 ID。")
    candidate = (projects_root / raw).resolve()
    if candidate.parent != projects_root.resolve() or not (candidate / "project.json").is_file():
        raise PreCutError("项目不存在，或不在当前项目目录中。")
    ensure_project(candidate)
    return candidate


def build_hub_server(projects_root: Path, *, host: str = "127.0.0.1", port: int = 8765) -> ThreadingHTTPServer:
    if not _loopback(host):
        raise PreCutError("PreCut 项目入口只允许绑定本机回环地址。")
    projects_root = Path(projects_root).expanduser().resolve()
    projects_root.mkdir(parents=True, exist_ok=True)
    ui_dir = _ui_dir()
    if not (ui_dir / "index.html").is_file():
        raise PreCutError(f"PreCut 入口界面缺失：{ui_dir / 'index.html'}")
    servers_lock = threading.RLock()
    project_servers: dict[str, dict[str, Any]] = {}

    def ensure_project_server(project_dir: Path) -> int:
        key = str(project_dir.resolve())
        with servers_lock:
            existing = project_servers.get(key)
            if existing and existing["thread"].is_alive():
                return int(existing["server"].server_address[1])
            server = build_ui_server(project_dir, host=host, port=0)
            thread = threading.Thread(target=server.serve_forever, name=f"precut-project-{project_dir.name}", daemon=True)
            thread.start()
            actual_port = int(server.server_address[1])
            project_servers[key] = {"server": server, "thread": thread, "port": actual_port}
            return actual_port

    class Handler(BaseHTTPRequestHandler):
        server_version = "PreCutHub/1.2.1"

        def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A002
            return

        def _json(self, status: int, payload: Any) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _body_json(self, max_bytes: int = 4 * 1024 * 1024) -> dict[str, Any]:
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                raise PreCutError("无效的 Content-Length。")
            if length <= 0 or length > max_bytes:
                raise PreCutError("请求体为空或超过大小限制。")
            raw = self.rfile.read(length)
            try:
                data = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise PreCutError("请求体不是合法 JSON。") from exc
            if not isinstance(data, dict):
                raise PreCutError("请求体必须是 JSON 对象。")
            return data

        def _send_path(self, path: Path, *, ctype: str | None = None) -> None:
            if not path.is_file():
                self.send_error(404)
                return
            data = path.read_bytes()
            ctype = ctype or mimetypes.guess_type(path.name)[0] or "application/octet-stream"
            if path.suffix.lower() == ".html":
                ctype = "text/html; charset=utf-8"
            elif path.suffix.lower() == ".js":
                ctype = "text/javascript; charset=utf-8"
            elif path.suffix.lower() == ".css":
                ctype = "text/css; charset=utf-8"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)

        def _hub_origin(self) -> str:
            return f"http://127.0.0.1:{self.server.server_address[1]}"

        def _project_route(self, path: str) -> tuple[str | None, str | None]:
            match = re.fullmatch(r"/api/projects/([^/]+)/(thumb|open)", path)
            if not match:
                return None, None
            return urllib.parse.unquote(match.group(1)), match.group(2)

        def _serve_static_or_api_get(self, path: str) -> bool:
            if path == "/":
                self._send_path(ui_dir / "index.html")
                return True
            if path == "/favicon.ico":
                self.send_response(204)
                self.end_headers()
                return True
            if path in {"/assets/hub.css", "/assets/hub.js"}:
                self._send_path(ui_dir / Path(path).name)
                return True
            if path == "/api/config":
                self._json(
                    200,
                    {
                        "projects_dir": str(projects_root),
                        "defaults": {"aspect": "16:9", "fps": 30, "bitrate": 8000},
                        "aspects": [{"key": k, "label": f"{k} · {w}×{h}", "width": w, "height": h} for k, (w, h) in ASPECTS.items()],
                        "fps_options": [24, 25, 30, 60],
                        "bitrate_options": [4000, 6000, 8000, 12000],
                    },
                )
                return True
            if path == "/api/roots":
                self._json(200, {"roots": hub_roots(projects_root)})
                return True
            if path == "/api/dirs":
                query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                target = query.get("path", [""])[0]
                self._json(200, list_directories(target, projects_root=projects_root))
                return True
            if path == "/api/projects":
                self._json(200, {"projects": list_hub_projects(projects_root), "projects_dir": str(projects_root)})
                return True
            project_id, action = self._project_route(path)
            if project_id and action == "thumb":
                project_dir = _project_dir_from_id(projects_root, project_id)
                for rel in ("review/thumbs/S001.jpg",):
                    file = project_dir / rel
                    if file.is_file():
                        self._send_path(file, ctype="image/jpeg")
                        return True
                library = load_library(project_dir)
                if library.get("clips"):
                    file = project_dir / "materials" / library["clips"][0]["id"] / "thumb.jpg"
                    if file.is_file():
                        self._send_path(file, ctype="image/jpeg")
                        return True
                self.send_error(404)
                return True
            return False

        def do_GET(self) -> None:  # noqa: N802
            path = urllib.parse.urlparse(self.path).path
            try:
                if not self._serve_static_or_api_get(path):
                    self.send_error(404)
            except PreCutError as exc:
                self._json(409, {"ok": False, "error": str(exc)})
            except Exception as exc:  # noqa: BLE001
                self._json(500, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})

        def do_HEAD(self) -> None:  # noqa: N802
            self.do_GET()

        def do_POST(self) -> None:  # noqa: N802
            path = urllib.parse.urlparse(self.path).path
            try:
                if path == "/api/projects":
                    body = self._body_json(max_bytes=8 * 1024 * 1024)
                    created = create_hub_project(projects_root, body)
                    project_dir = Path(created["project_dir"])
                    port = ensure_project_server(project_dir)
                    summary = _summary_of_project(project_dir, project_id=project_dir.name)
                    hub = self._hub_origin()
                    url = f"http://127.0.0.1:{port}/?hub={urllib.parse.quote(hub + '/', safe='')}"
                    self._json(200, {"ok": True, "project": summary, "url": url, "project_dir": str(project_dir), "output_kind": "images_only"})
                    return
                project_id, action = self._project_route(path)
                if project_id and action == "open":
                    project_dir = _project_dir_from_id(projects_root, project_id)
                    summary = _summary_of_project(project_dir, project_id=project_id)
                    if not summary.get("can_open"):
                        self._json(409, {"ok": False, "error": summary.get("open_hint") or "项目尚未准备好。", "project": summary})
                        return
                    port = ensure_project_server(project_dir)
                    hub = self._hub_origin()
                    url = f"http://127.0.0.1:{port}/?hub={urllib.parse.quote(hub + '/', safe='')}"
                    self._json(200, {"ok": True, "url": url, "project": summary})
                    return
                self._json(404, {"ok": False, "error": "not found"})
            except PreCutError as exc:
                self._json(409, {"ok": False, "error": str(exc)})
            except Exception as exc:  # noqa: BLE001
                self._json(500, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})

    server = ThreadingHTTPServer((host, int(port)), Handler)
    server.daemon_threads = True
    return server


def run_hub(projects_root: Path, *, host: str = "127.0.0.1", port: int = 8765, open_browser: bool = False) -> None:
    if not _loopback(host):
        raise PreCutError("PreCut 项目入口只允许绑定本机回环地址。")
    server = build_hub_server(projects_root, host=host, port=port)
    actual_port = int(server.server_address[1])
    url = f"http://{host}:{actual_port}/"
    print(f"PreCut 项目入口：{url}", flush=True)
    print(f"项目目录：{Path(projects_root).expanduser().resolve()}", flush=True)
    print("仅当前电脑可访问。按 Ctrl+C 或终止任务停止。", flush=True)
    if open_browser:
        try:
            webbrowser.open(url)
        except Exception:
            pass
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
