from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
from datetime import datetime
from fractions import Fraction
from pathlib import Path
from typing import Any, Iterable


class PreCutError(RuntimeError):
    """A user-facing PreCut error."""


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def stamp() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")


def clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def finite_number(value: Any, label: str) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise PreCutError(f"{label} 必须是数字，收到 {value!r}") from exc
    if not math.isfinite(number):
        raise PreCutError(f"{label} 必须是有限数字。")
    return number


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def read_json(path: Path) -> Any:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except FileNotFoundError as exc:
        raise PreCutError(f"找不到文件：{path}") from exc
    except json.JSONDecodeError as exc:
        raise PreCutError(f"JSON 格式错误：{path}：{exc}") from exc


def write_json(path: Path, data: Any) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    # Same-directory temp file keeps os.replace atomic, including under the
    # Windows workspace sandbox where the system temp directory may differ.
    handle = tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", newline="\n", delete=False, dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp"
    )
    try:
        with handle:
            handle.write(text)
        os.replace(handle.name, path)
    finally:
        if os.path.exists(handle.name):
            os.unlink(handle.name)
    return path


def write_text(path: Path, text: str) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


def _ffmpeg_env_candidates(which_name: str, exe_name: str) -> list[Path]:
    candidates: list[Path] = []
    for env_name in ("PRECUT_" + which_name.upper(), "ACTIONCUT_" + which_name.upper()):
        configured = os.environ.get(env_name)
        if configured:
            candidates.append(Path(configured).expanduser())
    found = shutil.which(which_name)
    if found:
        candidates.append(Path(found))
    package_root = Path(__file__).resolve().parent.parent
    candidates.append(package_root / "bin" / exe_name)
    # The workspace ships CutReady's FFmpeg next door. This is only a
    # convenience fallback; standalone installs can set PRECUT_FFMPEG.
    for dist in ("cutready", "actioncut"):
        base = package_root.parent / dist / "bin"
        candidates.extend([base / exe_name, base / which_name])
    return candidates


def find_ffmpeg() -> Path:
    for candidate in _ffmpeg_env_candidates("ffmpeg", "ffmpeg.exe" if os.name == "nt" else "ffmpeg"):
        if candidate.is_file():
            return candidate.resolve()
    raise PreCutError("找不到 ffmpeg。请安装 FFmpeg，或把 PRECUT_FFMPEG 设为 ffmpeg 可执行文件路径。")


def find_ffprobe() -> Path:
    candidates: list[Path] = []
    env = os.environ.get("PRECUT_FFPROBE") or os.environ.get("ACTIONCUT_FFPROBE")
    if env:
        candidates.append(Path(env).expanduser())
    try:
        candidates.append(find_ffmpeg().with_name("ffprobe.exe" if os.name == "nt" else "ffprobe"))
    except PreCutError:
        pass
    candidates.extend(_ffmpeg_env_candidates("ffprobe", "ffprobe.exe" if os.name == "nt" else "ffprobe"))
    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()
    raise PreCutError("找不到 ffprobe。请安装 FFmpeg，或把 PRECUT_FFPROBE 设为 ffprobe 可执行文件路径。")


def run_process(
    command: Iterable[str | Path],
    *,
    log_path: Path | None = None,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    timeout: float | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess:
    args = [str(x) for x in command]
    if log_path is not None:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("wb") as log:
            completed = subprocess.run(
                args,
                stdout=log,
                stderr=subprocess.STDOUT,
                cwd=str(cwd) if cwd else None,
                env=env,
                timeout=timeout,
                check=False,
            )
        if check and completed.returncode != 0:
            tail = log_path.read_bytes()[-5000:].decode("utf-8", errors="replace")
            raise PreCutError(f"命令执行失败（退出码 {completed.returncode}）：{args[0]}\n{tail}")
        return completed

    completed = subprocess.run(
        args,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=str(cwd) if cwd else None,
        env=env,
        timeout=timeout,
        check=False,
    )
    if check and completed.returncode != 0:
        err = completed.stderr.decode("utf-8", errors="replace")[-5000:]
        out = completed.stdout.decode("utf-8", errors="replace")[-2000:]
        raise PreCutError(f"命令执行失败（退出码 {completed.returncode}）：{args[0]}\n{err}\n{out}")
    return completed


def ffprobe_json(path: Path) -> dict[str, Any]:
    completed = run_process(
        [
            find_ffprobe(),
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            str(path),
        ]
    )
    try:
        return json.loads(completed.stdout.decode("utf-8-sig", errors="replace"))
    except json.JSONDecodeError as exc:
        raise PreCutError(f"ffprobe 输出无法解析：{path}") from exc


def parse_fraction(value: Any) -> float | None:
    if value in (None, "", "0/0"):
        return None
    try:
        result = float(Fraction(str(value)))
    except (ValueError, ZeroDivisionError):
        return None
    return result if math.isfinite(result) and result > 0 else None


def timecode(seconds: float, *, compact: bool = False) -> str:
    seconds = max(0.0, float(seconds))
    millis = int(round(seconds * 1000))
    hours, rem = divmod(millis, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    secs, msec = divmod(rem, 1000)
    if compact:
        return f"{hours:02d}:{minutes:02d}:{secs:02d}" if msec == 0 else f"{hours:02d}:{minutes:02d}:{secs:02d}.{msec:03d}"
    return f"{hours:02d}:{minutes:02d}:{secs:02d}.{msec:03d}"


def seconds_short(seconds: float) -> str:
    seconds = max(0.0, float(seconds))
    if seconds < 60:
        return f"{seconds:.1f}".rstrip("0").rstrip(".") + "s"
    minutes, sec = divmod(seconds, 60)
    return f"{int(minutes)}:{sec:04.1f}"


def safe_name(text: str, fallback: str = "PreCut") -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", text).strip().rstrip(". ")
    return cleaned[:80] or fallback


def slug(text: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9\u4e00-\u9fff]+", "-", text.strip()).strip("-")
    return cleaned[:40] or "precut"


def ensure_project(project_dir: Path) -> dict[str, Any]:
    project_dir = Path(project_dir).resolve()
    path = project_dir / "project.json"
    if not path.is_file():
        raise PreCutError(f"不是 PreCut 项目目录（缺少 project.json）：{project_dir}")
    data = read_json(path)
    if data.get("tool") != "PreCut":
        raise PreCutError(f"这不是 PreCut 项目（project.json 的 tool={data.get('tool')!r}）。")
    return data


def relative_posix(path: Path, root: Path) -> str:
    try:
        return Path(path).resolve().relative_to(Path(root).resolve()).as_posix()
    except ValueError:
        return Path(path).as_posix()


def load_library(project_dir: Path) -> dict[str, Any]:
    return read_json(Path(project_dir) / "library.json")


def clip_by_id(library: dict[str, Any], clip_id: str) -> dict[str, Any] | None:
    return next((c for c in library.get("clips", []) if c.get("id") == clip_id), None)


def human_size(num: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if abs(num) < 1024 or unit == "GB":
            return f"{num:.0f} {unit}" if unit == "B" else f"{num:.1f} {unit}"
        num /= 1024
    return f"{num:.1f} GB"

