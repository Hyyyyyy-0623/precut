from __future__ import annotations

import hashlib
import json
import os
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from .media import import_video_file
from .scriptparse import extract_keywords
from .util import PreCutError, ensure_project, now_iso, read_json, slug, write_json


USER_AGENT = "PreCut/1.2.1 (local storyboard tool; respectful metadata retrieval)"


def _strip_html(value: Any) -> str:
    text = re.sub(r"<[^>]+>", " ", str(value or ""))
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def _http_get_bytes(url: str, *, timeout: float = 25.0, max_bytes: int | None = None) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "*/*"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            if max_bytes is not None:
                data = response.read(max_bytes + 1)
                if len(data) > max_bytes:
                    raise PreCutError(f"远端响应超过上限 {max_bytes} bytes：{url}")
                return data
            return response.read()
    except urllib.error.HTTPError as exc:
        raise PreCutError(f"在线检索失败（HTTP {exc.code}）：{url}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise PreCutError(f"无法访问在线素材源：{exc}") from exc


def _http_json(url: str, *, headers: dict[str, str] | None = None, timeout: float = 25.0) -> Any:
    merged = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    merged.update(headers or {})
    request = urllib.request.Request(url, headers=merged)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8-sig", errors="replace"))
    except urllib.error.HTTPError as exc:
        raise PreCutError(f"在线检索失败（HTTP {exc.code}）：{url}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise PreCutError(f"无法访问在线素材源：{exc}") from exc
    except json.JSONDecodeError as exc:
        raise PreCutError(f"在线素材源返回了无法解析的数据：{url}") from exc


def _search_wikimedia(query: str, limit: int) -> list[dict[str, Any]]:
    params = {
        "action": "query",
        "generator": "search",
        "gsrsearch": f"{query} filetype:video",
        "gsrnamespace": "6",
        "gsrlimit": str(max(10, limit * 3)),
        "prop": "imageinfo",
        "iiprop": "url|mime|size|extmetadata",
        "format": "json",
        "formatversion": "2",
    }
    url = "https://commons.wikimedia.org/w/api.php?" + urllib.parse.urlencode(params)
    data = _http_json(url)
    pages = data.get("query", {}).get("pages", []) or []
    results: list[dict[str, Any]] = []
    for page in pages:
        info = (page.get("imageinfo") or [{}])[0]
        mime = str(info.get("mime") or "")
        if not mime.startswith("video/") or not info.get("url"):
            continue
        metadata = info.get("extmetadata") or {}
        license_name = _strip_html((metadata.get("LicenseShortName") or {}).get("value") or "未提供")
        artist = _strip_html((metadata.get("Artist") or {}).get("value") or "")
        description = _strip_html((metadata.get("ImageDescription") or {}).get("value") or page.get("title", ""))
        title = str(page.get("title") or "").removeprefix("File:")
        results.append(
            {
                "provider": "wikimedia",
                "identifier": str(page.get("pageid") or page.get("title") or title),
                "title": title,
                "description": description[:1600],
                "url": info.get("url"),
                "page_url": "https://commons.wikimedia.org/wiki/" + urllib.parse.quote(str(page.get("title") or "").replace(" ", "_")),
                "mime": mime,
                "size_bytes": info.get("size"),
                "width": info.get("width"),
                "height": info.get("height"),
                "duration": info.get("duration"),
                "thumbnail": None,
                "author": artist[:300],
                "license": {"type": "wikimedia_recorded", "name": license_name, "url": str((metadata.get("LicenseUrl") or {}).get("value") or "")},
                "tags": extract_keywords(title + " " + description, None)[:10],
            }
        )
        if len(results) >= limit:
            break
    return results


def _human_size_bytes(value: Any) -> int | None:
    try:
        n = float(value)
        return int(n)
    except (TypeError, ValueError):
        pass
    text = str(value or "").lower().replace(",", "").strip()
    match = re.match(r"([\d.]+)\s*(kb|mb|gb|k|m|g)?", text)
    if not match:
        return None
    n = float(match.group(1))
    unit = match.group(2) or ""
    multiplier = {"kb": 1000, "mb": 1000**2, "gb": 1000**3, "k": 1000, "m": 1000**2, "g": 1000**3}.get(unit, 1)
    return int(n * multiplier)


def _search_archive(query: str, limit: int) -> list[dict[str, Any]]:
    # Archive.org's Advanced Search API needs repeated fl[] params; use a list
    # of tuples so urlencode preserves them.
    params = [
        (
            "q",
            f"({query}) AND mediatype:movies AND -collection:tvarchive "
            "AND (format:MPEG4 OR format:\"h.264\" OR format:WebM OR format:\"MPEG-4\")",
        ),
        ("fl[]", "identifier"),
        ("fl[]", "title"),
        ("fl[]", "description"),
        ("fl[]", "creator"),
        ("fl[]", "licenseurl"),
        ("rows", str(max(5, limit * 2))),
        ("page", "1"),
        ("output", "json"),
    ]
    url = "https://archive.org/advancedsearch.php?" + urllib.parse.urlencode(params)
    data = _http_json(url)
    docs = data.get("response", {}).get("docs", []) or []
    results: list[dict[str, Any]] = []
    for doc in docs:
        identifier = doc.get("identifier")
        if not identifier:
            continue
        try:
            meta = _http_json(f"https://archive.org/metadata/{urllib.parse.quote(str(identifier))}", timeout=20)
        except PreCutError:
            continue
        candidates: list[dict[str, Any]] = []
        for file in meta.get("files", []) or []:
            name = str(file.get("name") or "")
            fmt = str(file.get("format") or "").lower()
            ext = Path(name).suffix.lower()
            if ext not in {".mp4", ".m4v", ".webm", ".mov", ".ogv"}:
                continue
            if not any(tag in fmt for tag in ("mpeg", "h.264", "webm", "matroska", "ogg video", "quicktime")):
                continue
            size = _human_size_bytes(file.get("size"))
            if size and size > 600 * 1024 * 1024:
                continue
            candidates.append({**file, "_size": size or 0})
        if not candidates:
            continue
        candidates.sort(key=lambda f: f.get("_size") or 10**18)
        file = candidates[0]
        name = str(file.get("name") or "")
        metadata = meta.get("metadata", {}) or {}
        description = _strip_html(doc.get("description") or metadata.get("description") or "")
        title = str(doc.get("title") or metadata.get("title") or identifier)
        license_url = doc.get("licenseurl") or metadata.get("licenseurl") or ""
        results.append(
            {
                "provider": "archive",
                "identifier": str(identifier),
                "title": title,
                "description": description[:1600],
                "url": f"https://archive.org/download/{urllib.parse.quote(str(identifier))}/{urllib.parse.quote(name)}",
                "page_url": f"https://archive.org/details/{urllib.parse.quote(str(identifier))}",
                "mime": "video/" + (Path(name).suffix.lower().lstrip(".") or "mp4"),
                "size_bytes": file.get("_size") or file.get("size"),
                "width": None,
                "height": None,
                "duration": file.get("length"),
                "thumbnail": f"https://archive.org/services/img/{urllib.parse.quote(str(identifier))}",
                "author": _strip_html(doc.get("creator") or metadata.get("creator") or "")[:300],
                "license": {
                    "type": "archive_org_recorded",
                    "name": "Internet Archive 条目许可（使用前请核对）",
                    "url": str(license_url or ""),
                },
                "tags": extract_keywords(title + " " + description, None)[:10],
            }
        )
        if len(results) >= limit:
            break
    return results


def _search_pexels(query: str, limit: int) -> list[dict[str, Any]]:
    api_key = os.environ.get("PEXELS_API_KEY", "").strip()
    if not api_key:
        raise PreCutError("Pexels 检索需要环境变量 PEXELS_API_KEY。也可以改用 --provider archive 或 --provider wikimedia。")
    params = urllib.parse.urlencode({"query": query, "per_page": str(max(1, min(80, limit))), "page": "1"})
    data = _http_json(
        "https://api.pexels.com/videos/search?" + params,
        headers={"Authorization": api_key},
        timeout=30,
    )
    results: list[dict[str, Any]] = []
    for video in data.get("videos", []) or []:
        files = video.get("video_files", []) or []
        # Prefer a high-definition landscape file, falling back to any usable
        # MP4 the API returns. These are direct download URLs.
        files = [f for f in files if str(f.get("file_type", "")).lower() == "video/mp4"]
        if not files:
            continue
        files.sort(key=lambda f: (0 if f.get("quality") == "hd" else 1, abs(int(f.get("width") or 0) - 1280)))
        chosen = files[0]
        title = str(video.get("url", "").rstrip("/").rsplit("/", 1)[-1] or "Pexels video")
        description = str(video.get("alt") or "").strip() or f"Pexels stock footage ({query})"
        results.append(
            {
                "provider": "pexels",
                "identifier": str(video.get("id")),
                "title": title,
                "description": description,
                "url": chosen.get("link"),
                "page_url": video.get("url"),
                "mime": "video/mp4",
                "size_bytes": None,
                "width": chosen.get("width") or video.get("width"),
                "height": chosen.get("height") or video.get("height"),
                "duration": video.get("duration"),
                "thumbnail": video.get("image"),
                "author": str((video.get("user") or {}).get("name") or ""),
                "license": {"type": "pexels", "name": "Pexels License", "url": "https://www.pexels.com/license/"},
                "tags": extract_keywords(" ".join([description, str(video.get("alt") or ""), query]), None)[:10],
            }
        )
        if len(results) >= limit:
            break
    return results


def search_online(query: str, *, provider: str = "archive", limit: int = 5) -> list[dict[str, Any]]:
    query = str(query or "").strip()
    if not query:
        raise PreCutError("在线检索需要 --query。")
    if provider not in {"archive", "wikimedia", "pexels"}:
        raise PreCutError("provider 支持 archive / wikimedia / pexels。")
    if provider == "wikimedia":
        results = _search_wikimedia(query, limit)
    elif provider == "archive":
        results = _search_archive(query, limit)
    else:
        results = _search_pexels(query, limit)
    for item in results:
        item["query"] = query
    return results


def _extension_for(candidate: dict[str, Any]) -> str:
    url_path = urllib.parse.urlparse(str(candidate.get("url") or "")).path
    ext = Path(url_path).suffix.lower()
    if ext and len(ext) <= 6:
        return ext
    mime = str(candidate.get("mime") or "").lower()
    return {
        "video/webm": ".webm",
        "video/mp4": ".mp4",
        "video/quicktime": ".mov",
        "video/ogg": ".ogv",
        "video/x-matroska": ".mkv",
    }.get(mime, ".mp4")


def download_file(url: str, out_path: Path, *, timeout: float = 40.0, max_bytes: int = 1_500_000_000) -> Path:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in {"http", "https"}:
        raise PreCutError("只能下载 http/https 直链素材。")
    out_path = Path(out_path).resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    temp = out_path.with_name(f".{out_path.name}.part")
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response, temp.open("wb") as handle:
            total = 0
            while True:
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise PreCutError(f"下载文件超过 {max_bytes} bytes 上限；为防止误下超大文件已中止。")
                handle.write(chunk)
        os.replace(temp, out_path)
        return out_path
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise PreCutError(f"下载素材失败：{url}：{exc}") from exc
    finally:
        if temp.exists():
            try:
                temp.unlink()
            except OSError:
                pass


def _record_attribution(project_dir: Path, entry: dict[str, Any]) -> None:
    path = project_dir / "downloads" / "attributions.json"
    entries = read_json(path) if path.is_file() else {"entries": []}
    entries.setdefault("entries", []).append(entry)
    write_json(path, entries)


def download_candidate(project_dir: Path, candidate: dict[str, Any], *, index: int = 1) -> dict[str, Any]:
    project_dir = Path(project_dir).resolve()
    ensure_project(project_dir)
    title = str(candidate.get("title") or "在线素材").strip()
    ext = _extension_for(candidate)
    digest = hashlib.sha1(url.encode("utf-8")).hexdigest()[:6]
    filename = f"dl_{now_iso()[:10].replace('-', '')}_{index:02d}_{digest}_{slug(title)}{ext}"
    out_path = project_dir / "downloads" / filename
    url = str(candidate.get("url") or "")
    if not url:
        raise PreCutError("候选素材没有可下载的 URL。")
    download_file(url, out_path)
    description = str(candidate.get("description") or "")
    tags = candidate.get("tags") if isinstance(candidate.get("tags"), list) else extract_keywords(title + description, None)
    clip = import_video_file(
        project_dir,
        out_path,
        title=title[:120],
        description=description[:2000],
        tags=[str(t) for t in tags][:20],
        source=str(candidate.get("provider") or "url"),
        origin_url=str(candidate.get("page_url") or url),
        license_info=candidate.get("license") or {"type": "unknown", "note": "请核实使用许可"},
        imported_metadata={
            "provider": candidate.get("provider"),
            "identifier": candidate.get("identifier"),
            "query": candidate.get("query") or "",
            "author": candidate.get("author") or "",
            "download_url": url,
            "page_url": candidate.get("page_url"),
            "thumbnail": candidate.get("thumbnail"),
            "source_width": candidate.get("width"),
            "source_height": candidate.get("height"),
            "source_duration_reported": candidate.get("duration"),
            "retrieved_at": now_iso(),
        },
    )
    _record_attribution(
        project_dir,
        {
            "clip_id": clip["id"],
            "title": title,
            "provider": candidate.get("provider"),
            "page_url": candidate.get("page_url"),
            "download_url": url,
            "author": candidate.get("author") or "",
            "license": candidate.get("license"),
            "retrieved_at": now_iso(),
            "file": str(out_path),
        },
    )
    return clip


def add_direct_url(
    project_dir: Path,
    *,
    url: str,
    title: str | None = None,
    description: str = "",
    tags: list[str] | None = None,
    page_url: str | None = None,
    license_name: str = "请核实（用户提供链接）",
) -> dict[str, Any]:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in {"http", "https"}:
        raise PreCutError("--url 必须是 http/https 视频直链。")
    name = Path(parsed.path).name or "video.mp4"
    ext = Path(name).suffix.lower()
    if ext not in {".mp4", ".mov", ".mkv", ".webm", ".m4v", ".avi", ".ogv"}:
        ext = ".mp4"
    digest = hashlib.sha1(url.encode("utf-8")).hexdigest()[:6]
    filename = f"url_{now_iso()[:10].replace('-', '')}_{digest}_{slug(title or Path(name).stem)}{ext}"
    out_path = project_dir / "downloads" / filename
    download_file(url, out_path)
    candidate = {
        "provider": "url",
        "identifier": None,
        "title": title or Path(name).stem,
        "description": description,
        "url": url,
        "page_url": page_url or url,
        "tags": tags or extract_keywords(title or Path(name).stem + " " + description, None),
        "license": {"type": "user_direct_url", "name": license_name, "url": page_url or ""},
        "author": "",
    }
    return download_candidate(project_dir, candidate, index=1)


def search_and_download(
    project_dir: Path,
    *,
    query: str,
    provider: str = "archive",
    limit: int = 5,
    download: int = 0,
    candidates_out: Path | None = None,
) -> dict[str, Any]:
    results = search_online(query, provider=provider, limit=limit)
    imported: list[dict[str, Any]] = []
    for index, candidate in enumerate(results[: max(0, download)], start=1):
        imported.append(download_candidate(project_dir, candidate, index=index))
    if candidates_out:
        write_json(candidates_out, {"query": query, "provider": provider, "candidates": results})
    return {"query": query, "provider": provider, "candidates": results, "imported": imported}
