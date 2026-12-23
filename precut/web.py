from __future__ import annotations

import json
import mimetypes
import re
import threading
import time
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .actions import ensure_action_bank
from .docgen import write_storyboard_documents
from .matching import load_storyboard, rank_actions, save_manual_edit
from .media import library_for_ui
from .render import extract_shot_thumbs, render_final, render_preview_mp4
from .review import (
    approval_state,
    load_manifest,
    preview_dirty,
    project_state,
    publish_review,
    read_final_status,
    record_decision,
    record_stage1_decision,
)
from .scriptparse import extract_keywords
from .util import (
    PreCutError,
    ensure_project,
    load_library,
    now_iso,
    read_json,
    sha256_file,
    stamp,
    write_json,
)


def _ui_dir() -> Path:
    return Path(__file__).resolve().parent / "ui"


def _start_final_job(project_dir: Path, approval: dict[str, Any]) -> dict[str, Any]:
    project_dir = Path(project_dir).resolve()
    job_id = f"{stamp()}-{uuid.uuid4().hex[:6]}"
    status_path = project_dir / "final" / "job_status.json"
    status: dict[str, Any] = {
        "job_id": job_id,
        "status": "rendering",
        "started_at": now_iso(),
        "finished_at": None,
        "error": None,
        "revision": approval.get("storyboard_revision"),
    }
    write_json(status_path, status)
    # The thread handle lives beside the serialisable record; never let it
    # leak into the JSON status file (it is not serialisable and caused the
    # UI to poll forever after a successful render).
    thread_status = status

    def run() -> None:
        try:
            state = approval_state(project_dir)
            if state.get("status") != "approved" or not state.get("effective"):
                raise PreCutError("确认在渲染前失效，已取消自动剪辑。")
            result = render_final(project_dir, approval=approval)
            try:
                write_storyboard_documents(project_dir, approval_label="已确认 · 成片已生成")
            except Exception:
                # The video is already verified; a reading-document refresh
                # failure must not turn a successful render into a failed job.
                pass
            thread_status.update(
                {
                    "status": "done",
                    "finished_at": now_iso(),
                    "file": result.get("file"),
                    "verification_ok": result.get("ok"),
                    "verification_file": str(project_dir / "final" / "verification.json"),
                    "final_report": str(project_dir / "final" / "final_report.md"),
                    "sha256": result.get("sha256"),
                    "duration": result.get("duration"),
                }
            )
        except Exception as exc:  # keep the failure visible in the editor
            thread_status.update({"status": "failed", "finished_at": now_iso(), "error": str(exc)[:4000]})
        finally:
            write_json(status_path, {k: v for k, v in thread_status.items() if not k.startswith("_")})

    thread = threading.Thread(target=run, name=f"precut-final-{job_id}", daemon=True)
    thread.start()
    status["_thread"] = thread
    return status


def build_ui_server(project_dir: Path, *, host: str = "127.0.0.1", port: int = 8765) -> ThreadingHTTPServer:
    project_dir = Path(project_dir).resolve()
    ensure_project(project_dir)
    if host not in {"127.0.0.1", "localhost", "::1"}:
        raise PreCutError("PreCut 检阅台只允许绑定本机回环地址，避免把本地素材暴露到局域网。")
    if not (project_dir / "storyboard" / "storyboard.json").is_file():
        raise PreCutError("尚未生成分镜；请先运行 precut match，然后再启动检阅台。")
    review_dir = project_dir / "review"
    ui_dir = _ui_dir()
    if not (ui_dir / "index.html").is_file():
        raise PreCutError(f"检阅台界面文件缺失：{ui_dir / 'index.html'}")
    lock = threading.RLock()
    job_lock = threading.Lock()
    active_job: dict[str, Any] = {"thread": None, "id": None}

    def load_state() -> dict[str, Any]:
        return project_state(project_dir)

    def save_edits(body: dict[str, Any]) -> dict[str, Any]:
        with lock:
            storyboard = save_manual_edit(project_dir, body)
            library = load_library(project_dir)
            extract_shot_thumbs(project_dir, storyboard, library)
            write_storyboard_documents(project_dir)
            return load_state()

    def do_preview() -> dict[str, Any]:
        with lock:
            storyboard = load_storyboard(project_dir)
            library = load_library(project_dir)
            extract_shot_thumbs(project_dir, storyboard, library)
            write_storyboard_documents(project_dir)
            info = render_preview_mp4(project_dir)
            publish_review(project_dir, info)
            write_storyboard_documents(project_dir)
            return load_state()

    def do_stage1_confirm(body: dict[str, Any]) -> dict[str, Any]:
        if body.get("confirmed") is not True:
            raise PreCutError("需要勾选「我已核对当前图片分镜本，确认进入阶段 2 动态预演」。")
        reviewer = str(body.get("reviewer") or "").strip()
        note = str(body.get("note") or "").strip()
        with lock:
            with job_lock:
                thread = active_job.get("thread")
                if thread is not None and thread.is_alive():
                    raise PreCutError("已有最终剪辑任务正在进行，无法更改阶段 1 确认。")
            state = record_stage1_decision(project_dir, reviewer=reviewer, note=note)
            write_storyboard_documents(project_dir)
            return {"ok": True, "stage1": state, "state": load_state()}

    def do_confirm(body: dict[str, Any]) -> dict[str, Any]:
        if body.get("confirmed") is not True:
            raise PreCutError("需要勾选「我已审阅当前版本的动态预演并同意生成最终成片」。")
        reviewer = str(body.get("reviewer") or "").strip()
        note = str(body.get("note") or "").strip()
        with lock:
            with job_lock:
                thread = active_job.get("thread")
                if thread is not None and thread.is_alive():
                    raise PreCutError("已有最终剪辑任务正在进行，请等待完成。")
            dirty, reason = preview_dirty(project_dir)
            if dirty:
                raise PreCutError(f"不能确认：{reason}。请先生成最新的阶段 2 动态预演。")
            state = record_decision(project_dir, decision="approved", reviewer=reviewer, note=note)
            write_storyboard_documents(project_dir)
            with job_lock:
                started = _start_final_job(project_dir, state.get("record") or {})
                active_job["thread"] = started.get("_thread")
                active_job["id"] = started.get("job_id")
            started_public = {k: v for k, v in started.items() if k != "_thread"}
            return {"ok": True, "job": started_public, "approval": state}

    class Handler(BaseHTTPRequestHandler):
        server_version = "PreCutUI/1.2.1"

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

        def _send_file(self, path: Path, *, ctype: str | None = None, attachment_name: str | None = None) -> None:
            if not path.is_file():
                self.send_error(404)
                return
            resolved = path.resolve()
            # Every caller resolves from a controlled allowlist; this is a
            # second line of defense against accidental traversal.
            ctype = ctype or mimetypes.guess_type(resolved.name)[0] or "application/octet-stream"
            if resolved.suffix.lower() == ".html":
                ctype = "text/html; charset=utf-8"
            elif resolved.suffix.lower() == ".json":
                ctype = "application/json; charset=utf-8"
            elif resolved.suffix.lower() == ".md":
                ctype = "text/markdown; charset=utf-8"
            elif resolved.suffix.lower() == ".mp4":
                ctype = "video/mp4"
            size = resolved.stat().st_size
            range_header = self.headers.get("Range")
            start, end = 0, size - 1
            partial = False
            if range_header:
                match = re.fullmatch(r"bytes=(\d*)-(\d*)", range_header.strip())
                if not match:
                    self.send_error(416)
                    return
                if match.group(1):
                    start = int(match.group(1))
                    if match.group(2):
                        end = min(int(match.group(2)), size - 1)
                elif match.group(2):
                    start = max(0, size - int(match.group(2)))
                if start > end or start >= size:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.end_headers()
                    return
                partial = True
            length = end - start + 1
            self.send_response(206 if partial else 200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(length))
            self.send_header("Accept-Ranges", "bytes")
            if partial:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            if attachment_name:
                self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{urllib.parse.quote(attachment_name)}")
            self.end_headers()
            if self.command == "HEAD":
                return
            with resolved.open("rb") as handle:
                handle.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = handle.read(min(1024 * 1024, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)

        def _serve_special(self, path: str) -> bool:
            if path == "/":
                self._send_file(ui_dir / "index.html")
                return True
            if path == "/favicon.ico":
                self.send_response(204)
                self.end_headers()
                return True
            if path in {"/assets/app.css", "/assets/app.js"}:
                self._send_file(ui_dir / Path(path).name)
                return True
            if path == "/api/state":
                self._json(200, load_state())
                return True
            if path == "/api/poll":
                state = load_state()
                self._json(
                    200,
                    {
                        "latest_revision": state.get("latest_revision"),
                        "dirty": state.get("dirty"),
                        "dirty_reason": state.get("dirty_reason"),
                        "stage1": state.get("stage1"),
                        "current_stage": state.get("current_stage"),
                        "approval": state.get("approval"),
                        "final_status": state.get("final_status"),
                        "final": state.get("final"),
                        "outputs": state.get("outputs"),
                    },
                )
                return True
            if path == "/api/search":
                parsed = urllib.parse.urlparse(self.path)
                query = urllib.parse.parse_qs(parsed.query).get("q", [""])[0].strip()
                limit = 30
                try:
                    limit = max(1, min(100, int(urllib.parse.parse_qs(parsed.query).get("limit", ["30"])[0])))
                except ValueError:
                    pass
                library = load_library(project_dir)
                if query:
                    bank = ensure_action_bank(project_dir)
                    candidates = rank_actions(
                        bank,
                        library,
                        text=query,
                        keywords=extract_keywords(query),
                        target_duration=3.0,
                        limit=limit,
                    )
                else:
                    candidates = []
                self._json(200, {"query": query, "candidates": candidates})
                return True
            if path == "/storyboard.html":
                self._send_file(project_dir / "storyboard" / "storyboard.html")
                return True
            if path == "/storyboard-image.png":
                self._send_file(project_dir / "storyboard" / "image-storyboard.png")
                return True
            if path == "/actions/action_bank.html":
                self._send_file(project_dir / "actions" / "action_bank.html")
                return True
            if path.startswith("/actions/"):
                rest = path[len("/actions/") :]
                relative_image = re.fullmatch(r"(A\d{3,6})/(still|strip|start|end)\.jpg", rest)
                if relative_image:
                    self._send_file(project_dir / "actions" / relative_image.group(1) / f"{relative_image.group(2)}.jpg", ctype="image/jpeg")
                    return True
            if path.startswith("/actions/"):
                rest = path[len("/actions/") :]
                match = re.fullmatch(r"(still|strip|start|end)/(A\d{3,6})", rest)
                if match:
                    filename = {"still": "still.jpg", "strip": "strip.jpg", "start": "start.jpg", "end": "end.jpg"}[match.group(1)]
                    self._send_file(project_dir / "actions" / match.group(2) / filename, ctype="image/jpeg")
                else:
                    self.send_error(404)
                return True
            if path.startswith("/review/thumbs/"):
                name = path[len("/review/thumbs/") :]
                if re.fullmatch(r"S\d{2,5}\.jpg", name):
                    self._send_file(review_dir / "thumbs" / name)
                else:
                    self.send_error(404)
                return True
            if path in {"/review/animatic.mp4", "/review/poster.jpg"}:
                self._send_file(review_dir / Path(path).name)
                return True
            if path.startswith("/media/thumb/"):
                clip_id = path[len("/media/thumb/") :]
                if re.fullmatch(r"M\d{2,6}", clip_id):
                    self._send_file(project_dir / "materials" / clip_id / "thumb.jpg")
                else:
                    self.send_error(404)
                return True
            if path.startswith("/media/sheet/"):
                clip_id = path[len("/media/sheet/") :]
                if re.fullmatch(r"M\d{2,6}", clip_id):
                    self._send_file(project_dir / "materials" / clip_id / "sheet_01.jpg")
                else:
                    self.send_error(404)
                return True
            if path.startswith("/final/"):
                name = urllib.parse.unquote(path[len("/final/") :])
                if re.fullmatch(r"[^/\\]+\.mp4", name):
                    self._send_file(project_dir / "final" / name)
                else:
                    self.send_error(404)
                return True
            if path.startswith("/download/"):
                name = path[len("/download/") :]
                allowed = {
                    "storyboard.csv": (project_dir / "storyboard" / "storyboard.csv", "text/csv; charset=utf-8", "PreCut-storyboard.csv"),
                    "storyboard.md": (project_dir / "storyboard" / "storyboard.md", "text/markdown; charset=utf-8", "PreCut-storyboard.md"),
                    "image-storyboard.png": (project_dir / "storyboard" / "image-storyboard.png", "image/png", "PreCut-image-storyboard.png"),
                    "subtitles.srt": (project_dir / "storyboard" / "subtitles.srt", "text/plain; charset=utf-8", "PreCut-subtitles.srt"),
                    "final_report.md": (project_dir / "final" / "final_report.md", "text/markdown; charset=utf-8", "PreCut-final-report.md"),
                    "verification.json": (project_dir / "final" / "verification.json", "application/json; charset=utf-8", "PreCut-verification.json"),
                    "attributions.json": (project_dir / "downloads" / "attributions.json", "application/json; charset=utf-8", "PreCut-attributions.json"),
                    "action_bank.csv": (project_dir / "actions" / "action_bank.csv", "text/csv; charset=utf-8", "PreCut-action-bank.csv"),
                    "action_bank.json": (project_dir / "actions" / "action_bank.json", "application/json; charset=utf-8", "PreCut-action-bank.json"),
                }
                if name not in allowed:
                    self.send_error(404)
                    return True
                path_obj, ctype, attach = allowed[name]
                self._send_file(path_obj, ctype=ctype, attachment_name=attach)
                return True
            return False

        def do_GET(self) -> None:  # noqa: N802
            path = urllib.parse.urlparse(self.path).path
            try:
                if not self._serve_special(path):
                    self.send_error(404)
            except (PreCutError, OSError) as exc:
                self._json(500, {"ok": False, "error": str(exc)})

        def do_HEAD(self) -> None:  # noqa: N802
            self.do_GET()

        def do_POST(self) -> None:  # noqa: N802
            path = urllib.parse.urlparse(self.path).path
            try:
                if path == "/api/save":
                    body = self._body_json()
                    self._json(200, {"ok": True, "state": save_edits(body)})
                    return
                if path == "/api/preview":
                    self._json(200, {"ok": True, "state": do_preview()})
                    return
                if path == "/api/rematch":
                    body = self._body_json(max_bytes=512 * 1024)
                    library = load_library(project_dir)
                    keywords = body.get("keywords")
                    if isinstance(keywords, str):
                        keywords = extract_keywords(keywords)
                    if not isinstance(keywords, list):
                        keywords = []
                    try:
                        target = float(body.get("target_duration") or 3.0)
                    except (TypeError, ValueError):
                        target = 3.0
                    try:
                        limit = max(1, min(100, int(body.get("limit") or 30)))
                        offset = max(0, min(5000, int(body.get("offset") or 0)))
                    except (TypeError, ValueError):
                        limit, offset = 30, 0
                    bank = ensure_action_bank(project_dir)
                    all_candidates = rank_actions(
                        bank,
                        library,
                        text=str(body.get("text") or ""),
                        keywords=[str(x) for x in keywords][:16],
                        target_duration=target,
                        limit=10000,
                        used_clip_ids=[str(x) for x in body.get("used_clip_ids", []) if isinstance(body.get("used_clip_ids"), list)][:100],
                        used_action_ids=[str(x) for x in body.get("used_action_ids", []) if isinstance(body.get("used_action_ids"), list)][:200],
                    )
                    candidates = all_candidates[offset : offset + limit]
                    self._json(200, {"ok": True, "candidates": candidates, "total": len(all_candidates), "limit": limit, "offset": offset})
                    return
                if path == "/api/confirm":
                    body = self._body_json(max_bytes=128 * 1024)
                    self._json(200, do_confirm(body))
                    return
                if path == "/api/stage1/confirm":
                    body = self._body_json(max_bytes=128 * 1024)
                    self._json(200, do_stage1_confirm(body))
                    return
                if path == "/api/reject":
                    body = self._body_json(max_bytes=128 * 1024)
                    state = record_decision(
                        project_dir,
                        decision="rejected",
                        reviewer=str(body.get("reviewer") or ""),
                        note=str(body.get("note") or ""),
                    )
                    self._json(200, {"ok": True, "state": load_state(), "approval": state})
                    return
                self._json(404, {"ok": False, "error": "not found"})
            except PreCutError as exc:
                self._json(409, {"ok": False, "error": str(exc)})
            except Exception as exc:  # noqa: BLE001 - surface friendly error to local UI
                self._json(500, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})

    server = ThreadingHTTPServer((host, int(port)), Handler)
    server.daemon_threads = True
    return server


def serve_ui(project_dir: Path, *, host: str = "127.0.0.1", port: int = 8765) -> None:
    server = build_ui_server(project_dir, host=host, port=port)
    actual_port = server.server_address[1]
    print(f"PreCut 检阅台：http://{host}:{actual_port}/", flush=True)
    print(f"项目：{project_dir}", flush=True)
    print("仅当前电脑可访问。按 Ctrl+C 或终止任务停止。", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
