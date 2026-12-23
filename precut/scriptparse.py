from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from .util import PreCutError, ensure_project, now_iso, write_json, write_text


STOPWORDS = {
    # Structural / grammar words that add noise to visual matching.
    "的",
    "了",
    "在",
    "是",
    "和",
    "与",
    "及",
    "或",
    "这",
    "那",
    "一个",
    "一种",
    "一些",
    "我们",
    "你们",
    "他们",
    "她们",
    "它们",
    "这个",
    "那个",
    "这些",
    "那些",
    "然后",
    "接着",
    "开始",
    "最后",
    "起来",
    "一下",
    "画面",
    "镜头",
    "旁白",
    "画外音",
    "字幕",
    "镜头里",
    "这时",
    "此时",
    "已经",
    "还是",
    "可以",
    "没有",
    "不是",
    "就是",
    "什么",
    "怎么",
    "为了",
    "因为",
    "所以",
    "如果",
    "但是",
    "而且",
    "并且",
    "而",
    "也",
    "就",
    "都",
    "很",
    "把",
    "被",
    "让",
    "给",
    "到",
    "从",
    "向",
    "但",
    "却",
    "又",
    "还",
    "有",
    "着",
    "过",
    "中",
    "里",
    "上",
    "下",
    "时",
    "the",
    "a",
    "an",
    "and",
    "or",
    "of",
    "to",
    "in",
    "on",
    "at",
    "for",
    "with",
    "is",
    "are",
    "was",
    "were",
    "this",
    "that",
    "it",
    "as",
    "by",
    "from",
    "be",
    "into",
    "over",
}

# Common visual nouns. When present in the script they become explicit visual
# search terms even when the author did not write a keyword line.
VISUAL_LEXICON = {
    "清晨",
    "黎明",
    "日出",
    "朝阳",
    "晨光",
    "阳光",
    "城市",
    "都市",
    "街道",
    "街头",
    "马路",
    "建筑",
    "高楼",
    "天际线",
    "咖啡",
    "咖啡杯",
    "笔记本",
    "书桌",
    "办公桌",
    "雨",
    "雨天",
    "下雨",
    "雨夜",
    "雨伞",
    "霓虹",
    "灯光",
    "列车",
    "地铁",
    "火车",
    "车窗",
    "车站",
    "旅途",
    "山",
    "群山",
    "山脉",
    "云海",
    "云",
    "海",
    "大海",
    "海边",
    "海浪",
    "浪花",
    "海岸",
    "沙滩",
    "森林",
    "树林",
    "树叶",
    "林间",
    "夜晚",
    "夜色",
    "夜景",
    "星空",
    "月亮",
    "夜景",
    "夕阳",
    "日落",
    "黄昏",
    "黄昏",
    "人物",
    "背影",
    "笑脸",
    "奔跑",
    "行走",
    "工作",
    "打字",
    "阅读",
    "写作",
    "行人",
    "人群",
    "家",
    "房间",
    "窗",
    "窗外",
    "河",
    "湖",
    "桥",
    "公园",
    "花",
    "鸟",
    "云",
    "光",
    "city",
    "sunrise",
    "sunset",
    "dawn",
    "morning",
    "coffee",
    "rain",
    "street",
    "subway",
    "train",
    "mountain",
    "ocean",
    "waves",
    "night",
    "forest",
    "sunlight",
}


def _normalized(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "").replace("\u3000", " ")).strip()


def _split_keywords(raw: str) -> list[str]:
    items = re.split(r"[,，、;；/|｜\n]+", raw)
    result: list[str] = []
    seen: set[str] = set()
    for item in items:
        token = item.strip().strip("#").strip()
        if not token:
            continue
        if token.casefold() not in seen:
            seen.add(token.casefold())
            result.append(token[:40])
    return result[:16]


def query_tokens(text: str) -> list[str]:
    """Language-light tokenizer used for Chinese/English visual retrieval."""
    lowered = str(text or "").lower()
    tokens: list[str] = []
    for word in re.findall(r"[a-z][a-z0-9_\-]{1,}", lowered):
        if word not in STOPWORDS and word not in tokens:
            tokens.append(word)
    for run in re.findall(r"[\u4e00-\u9fff]+", lowered):
        if len(run) == 1:
            if run not in STOPWORDS and run not in tokens:
                tokens.append(run)
            continue
        # Bigrams are the smallest useful unit for this dependency-free
        # Chinese search. Keep individual meaningful characters as fallback.
        for i in range(len(run) - 1):
            gram = run[i : i + 2]
            if gram not in STOPWORDS and gram not in tokens:
                tokens.append(gram)
        if len(run) <= 4 and run not in STOPWORDS and run not in tokens:
            tokens.append(run)
    return tokens


def extract_keywords(text: str, explicit: list[str] | None = None) -> list[str]:
    if explicit:
        cleaned = [k.strip().lower() for k in explicit if str(k).strip()]
        if cleaned:
            return list(dict.fromkeys(cleaned))[:16]
    lowered = str(text or "").lower()
    found: list[str] = []
    for word in sorted(VISUAL_LEXICON, key=len, reverse=True):
        needle = word.lower()
        if needle in lowered and needle not in found:
            found.append(needle)
    # Supplement with high-information Chinese bigrams and English words.
    for token in query_tokens(text):
        if re.fullmatch(r"[\u4e00-\u9fff]{2}", token) and token in STOPWORDS:
            continue
        if token not in found:
            found.append(token)
    return found[:12]


def estimate_duration(text: str, *, chars_per_second: float = 4.2, minimum: float = 2.0, maximum: float = 8.0) -> float:
    visible = re.sub(r"\s+", "", str(text or ""))
    cjk = len(re.findall(r"[\u4e00-\u9fff]", visible))
    words = len(re.findall(r"[A-Za-z]+", visible))
    punctuation = len(re.findall(r"[，,。.!！?？；;：:、…—]", visible))
    units = cjk + words * 1.8 + punctuation * 0.45
    raw = units / max(1.0, chars_per_second) + 0.55
    return round(max(minimum, min(maximum, raw)), 1)


def _clock_to_seconds(clock: str) -> float:
    parts = [int(p) for p in clock.split(":")]
    if len(parts) == 2:
        minutes, seconds = parts
        return minutes * 60 + seconds
    if len(parts) == 3:
        hours, minutes, seconds = parts
        return hours * 3600 + minutes * 60 + seconds
    raise ValueError(clock)


_TIMESTAMP_RANGE = re.compile(
    r"^\s*\[?\(?(\d{1,2}:\d{2}(?::\d{2})?)\s*[-–—~至到]\s*(\d{1,2}:\d{2}(?::\d{2})?)\]?\)?\s*[|｜:：\-—]?\s*(.*)$"
)


def _parse_timestamp_prefix(line: str) -> tuple[float | None, str]:
    match = _TIMESTAMP_RANGE.match(line)
    if not match:
        return None, line
    try:
        start = _clock_to_seconds(match.group(1))
        end = _clock_to_seconds(match.group(2))
    except ValueError:
        return None, line
    if end <= start or end - start > 300:
        return None, line
    return round(end - start, 3), match.group(3).strip()


_BRACKET_DURATION = re.compile(
    r"(?:^|[\s|｜。！？!?，,；;])(?:[\[(（【]\s*(?:约|时长\s*[:：]?\s*|duration\s*[:：]?\s*)?(\d+(?:\.\d+)?)\s*(?:s|秒|sec|seconds?)\s*[\])）】]|(?:时长|duration|dur)\s*[:：=]\s*(\d+(?:\.\d+)?)\s*(?:s|秒|sec)?)",
    re.IGNORECASE,
)


def _extract_duration_and_clean(text: str) -> tuple[float | None, str, list[str]]:
    notes: list[str] = []
    found: float | None = None
    match = _BRACKET_DURATION.search(text)
    if match:
        raw = match.group(1) or match.group(2)
        try:
            value = float(raw)
        except (TypeError, ValueError):
            value = 0.0
        if 0.2 <= value <= 300:
            found = round(value, 3)
            text = (text[: match.start()] + " " + text[match.end() :]).strip()
            notes.append(f"显式时长 {value:g}s")
    return found, _normalized(text), notes


_KEYWORD_LINE = re.compile(r"(?:^|\s|\|)\s*(?:关键词|关键字|tags?|keywords?)\s*[:：]\s*([^\n]+)$", re.IGNORECASE)
_KEYWORD_INLINE = re.compile(r"[\[【(（]\s*(?:关键词|关键字|tags?|keywords?)\s*[:：]\s*([^\]】)）]+)[\]】)）]", re.IGNORECASE)


def _extract_keywords_from_block(text: str) -> tuple[list[str], str]:
    lines = text.splitlines()
    keywords: list[str] = []
    kept: list[str] = []
    for line in lines:
        match = _KEYWORD_LINE.search(line)
        if match:
            keywords.extend(_split_keywords(match.group(1)))
            # Remove only the metadata part; keep any prose before it.
            remainder = line[: match.start()].strip(" |｜:：-\t")
            if remainder:
                kept.append(remainder)
        else:
            kept.append(line)
    text = "\n".join(kept)

    def inline_repl(match: re.Match[str]) -> str:
        keywords.extend(_split_keywords(match.group(1)))
        return ""

    text = _KEYWORD_INLINE.sub(inline_repl, text)
    return list(dict.fromkeys(keywords)), _normalized(text)


_SHOT_MARKER = re.compile(
    r"^\s*(?:#{2,6}\s*)?"
    r"(?:"
    r"(?:镜头|分镜|Shot|Scene)\s*#?\s*(\d{1,4})"
    r"|\[?\s*(?:S|SHOT|SCENE)\s*[-#]?\s*(\d{1,4})\s*[\]】)）]?"
    r"|\[(\d{1,4})\]"
    r"|(\d{1,4})\s*[|｜.、)]"
    r")"
    r"(?=\s|$|[：:|｜\-—])",
    re.IGNORECASE,
)


def _parse_line_shot_marker(line: str) -> tuple[str | None, str]:
    """Split an explicit shot number from the rest of a line."""
    match = _SHOT_MARKER.match(str(line or ""))
    if not match:
        return None, str(line or "")
    number = next(g for g in match.groups() if g is not None)
    marker = match.group(0).strip().lstrip("#").strip()
    remainder = re.sub(r"^[\s|｜:：\-—]+", "", str(line or "")[match.end() :]).strip()
    return marker, remainder


def _heading_parse(line: str) -> dict[str, Any]:
    raw = line.strip()
    marker, remainder = _parse_line_shot_marker(raw)
    remainder = re.sub(r"^#{2,6}\s*", "", remainder).strip().rstrip("#").strip()
    parts = [p.strip() for p in re.split(r"\s*[|｜]\s*", remainder) if p.strip()]
    title_parts: list[str] = []
    keywords: list[str] = []
    duration: float | None = None
    inline_body = ""
    for part in parts:
        cleaned = part.strip()
        if re.fullmatch(r"(?:S|SHOT|SCENE)?\s*-?\s*\d{1,4}", cleaned, re.IGNORECASE) or re.fullmatch(
            r"(?:镜头|分镜)\s*#?\s*\d{1,4}", cleaned
        ):
            marker = marker or cleaned
            continue
        kw = re.match(r"^(?:关键词|关键字|tags?|keywords?)\s*[:：]\s*(.+)$", cleaned, re.IGNORECASE)
        if kw:
            keywords.extend(_split_keywords(kw.group(1)))
            continue
        dur = re.fullmatch(r"(?:时长|duration)\s*[:：=]?\s*(\d+(?:\.\d+)?)\s*(?:s|秒|sec|seconds?)?", cleaned, re.IGNORECASE) or re.fullmatch(
            r"[\[(（]?\s*(?:约)?\s*(\d+(?:\.\d+)?)\s*(?:s|秒|sec|seconds?)\s*[\])）]?", cleaned, re.IGNORECASE
        )
        if dur:
            value = float(dur.group(1))
            if 0.2 <= value <= 300:
                duration = value
                continue
        title_parts.append(cleaned)
    # "镜头1：城市在晨光里醒来。" / "S01 城市在晨光里醒来。" carries its body
    # on the same line; never duplicate it as both heading and body. A short
    # title like "S01 街角" stays a heading.
    if marker and "|" not in remainder and "｜" not in remainder and len(title_parts) == 1:
        candidate = title_parts[0]
        m = _SHOT_MARKER.match(raw)
        after_marker = raw[m.end() :].lstrip() if m else ""
        colon_body = after_marker.startswith(("：", ":")) and len(candidate) >= 6
        prose_body = len(candidate) >= 8 and any(ch in candidate for ch in "，。！？,.!?；;")
        if (colon_body or prose_body) and not re.match(
            r"^(?:关键词|关键字|时长|duration|tags?|keywords?)\s*[:：]", candidate, re.IGNORECASE
        ):
            inline_body = candidate
            title_parts = []
    heading = " · ".join(title_parts) if title_parts else ""
    shot_number = None
    if marker:
        digits = re.search(r"\d{1,4}", marker)
        shot_number = int(digits.group(0)) if digits else None
    return {
        "heading": heading,
        "keywords": keywords,
        "duration": duration,
        "marker": marker,
        "shot_number": shot_number,
        "inline_body": inline_body,
        "raw": raw,
    }


def _is_shot_heading(line: str) -> bool:
    stripped = line.strip()
    marker, _ = _parse_line_shot_marker(stripped)
    if marker:
        return True
    if re.match(r"^#{2,6}\s+\S", stripped):
        return True
    return False


def _clean_plain_line(line: str) -> str:
    line = line.strip()
    line = re.sub(r"^(?:[-*+]|\d+[.)、])\s+", "", line)
    line = re.sub(r"^>\s*", "", line)
    return line.strip()


def _split_sentences(paragraph: str) -> list[str]:
    # Keep terminal punctuation with the sentence; don't split inside common
    # abbreviations or decimal numbers.
    # Inline metadata often follows a sentence terminator, e.g.
    # "城市醒来。[3.5s] 关键词：城市、晨光". Do not turn that metadata tail
    # into a phantom shot of its own.
    chunks = re.split(
        r"(?<=[。！？!?])(?![”’」』）)]|\s*(?:[\[(（【]|(?:关键词|关键字|tags?|keywords?|时长|duration)\s*[:：=]))",
        paragraph,
    )
    return [c.strip() for c in chunks if c.strip()]


def _narration_from_text(text: str) -> str:
    cleaned = _normalized(text)
    cleaned = re.sub(
        r"^(?:旁白|画外音|解说|字幕|台词|对白|VO|V\.?O\.?)\s*[:：]\s*",
        "",
        cleaned,
        flags=re.IGNORECASE,
    )
    return cleaned.strip()


_SHOT_MARKER_CANON = re.compile(
    r"^\s*(?:#{2,6}\s*)?(?:[\[【(（]?\s*(?:S|SHOT|SCENE|镜头|分镜)?\s*[-#]?\s*\d{1,4}\s*[\]】)）]?(?:[：:|｜\-—]+\s*)?)",
    re.IGNORECASE,
)
_PUNCT_STRIP = re.compile(r"[\s，。！？、；：,.!?;:|｜\-—()（）\[\]【】\"'“”‘’…]+")


def _shot_content_key(text: str) -> str:
    cleaned = _SHOT_MARKER_CANON.sub("", str(text or ""))
    return _PUNCT_STRIP.sub("", cleaned).lower()


def _marker_number(marker: Any) -> int | None:
    if marker is None:
        return None
    digits = re.search(r"\d{1,4}", str(marker))
    return int(digits.group(0)) if digits else None


def _dedupe_shots(shots: list[dict[str, Any]], warnings: list[str]) -> list[dict[str, Any]]:
    """Keep one shot per explicit shot number and per distinct body text."""
    kept: list[dict[str, Any]] = []
    for shot in shots:
        key = _shot_content_key(shot.get("text") or shot.get("heading") or "")
        number = _marker_number(shot.get("marker") or shot.get("shot_number"))
        duplicate_idx = None
        same_number = False
        for idx, existing in enumerate(kept):
            existing_number = _marker_number(existing.get("marker") or existing.get("shot_number"))
            existing_key = existing.get("_content_key", "")
            if number is not None and existing_number is not None and number == existing_number:
                duplicate_idx = idx
                same_number = True
                break
            if key and existing_key and (key == existing_key or (len(key) >= 8 and len(existing_key) >= 8 and (key in existing_key or existing_key in key))):
                duplicate_idx = idx
                break
        if duplicate_idx is not None:
            existing = kept[duplicate_idx]
            if same_number and key and key != existing.get("_content_key", ""):
                # Same shot number written twice: merge distinct beats, never
                # repeat the same sentence inside one shot.
                existing_lines = [s.strip() for s in existing.get("text", "").splitlines() if s.strip()]
                new_lines = [s.strip() for s in str(shot.get("text") or "").splitlines() if s.strip()]
                merged = existing_lines + [line for line in new_lines if _shot_content_key(line) not in {_shot_content_key(x) for x in existing_lines}]
                existing["text"] = "\n".join(merged)
                existing["narration"] = _narration_from_text(existing["text"])
                existing["keywords"] = list(dict.fromkeys((existing.get("keywords") or []) + (shot.get("keywords") or [])))[:16]
                existing["_content_key"] = _shot_content_key(existing["text"])
            warnings.append(
                f"{shot['id']} 与 {existing['id']} 的"
                + ("分镜号重复，已合并" if same_number else "分镜正文重复，已去除")
                + "。"
            )
            continue
        shot = dict(shot)
        shot["_content_key"] = key
        kept.append(shot)
    for index, shot in enumerate(kept, start=1):
        shot.pop("_content_key", None)
        shot["id"] = f"S{index:03d}"
        shot["order"] = index
    return kept


def _make_shot(
    index: int,
    *,
    heading: str,
    text: str,
    keywords: list[str],
    duration: float | None,
    duration_source: str,
    notes: list[str],
    raw: str,
    default_duration: float | None,
    chars_per_second: float,
    marker: str | None = None,
    shot_number: int | None = None,
) -> dict[str, Any]:
    if not text:
        text = heading
    if duration is None:
        if default_duration:
            duration = float(default_duration)
            duration_source = "default"
        else:
            duration = estimate_duration(text, chars_per_second=chars_per_second)
            duration_source = "estimated"
    if not heading:
        plain = re.sub(r"\s+", " ", text).strip()
        heading = plain[:18] + ("…" if len(plain) > 18 else "")
    final_keywords = extract_keywords(f"{heading} {text}", keywords)
    return {
        "id": f"S{index:03d}",
        "order": index,
        "marker": marker,
        "shot_number": shot_number,
        "heading": heading.strip(),
        "text": text,
        "narration": _narration_from_text(text),
        "keywords": final_keywords,
        "target_duration": round(float(duration), 3),
        "duration_source": duration_source,
        "parse_notes": notes,
        "raw": raw.strip(),
    }


def parse_script(
    text: str,
    *,
    title: str | None = None,
    default_duration: float | None = None,
    split_mode: str = "auto",
    chars_per_second: float = 4.2,
) -> dict[str, Any]:
    if not isinstance(text, str) or not text.strip():
        raise PreCutError("脚本内容为空，无法拆解镜头。")
    if default_duration is not None and not 0.2 <= float(default_duration) <= 300:
        raise PreCutError("default_duration 须在 0.2–300 秒之间。")
    if split_mode not in {"auto", "paragraph", "sentence", "line"}:
        raise PreCutError("split_mode 支持 auto / paragraph / sentence / line。")
    normalized = text.replace("\r\n", "\n").replace("\r", "\n").replace("\ufeff", "").strip()
    lines = normalized.splitlines()
    warnings: list[str] = []
    inferred_title: str | None = None

    # YAML-ish front matter: title: xxx
    if lines and lines[0].strip() == "---":
        for i in range(1, min(len(lines), 30)):
            if lines[i].strip() == "---":
                front = lines[1:i]
                for row in front:
                    match = re.match(r"^\s*(?:title|标题)\s*[:：]\s*(.+)\s*$", row, re.IGNORECASE)
                    if match:
                        inferred_title = match.group(1).strip().strip('"\'')
                lines = lines[i + 1 :]
                break

    # The first level-1 heading is the document title, not a shot.
    for i, line in enumerate(lines):
        match = re.match(r"^#\s+(.+?)\s*#*$", line.strip())
        if match:
            if inferred_title is None:
                inferred_title = match.group(1).strip()
            lines = lines[:i] + lines[i + 1 :]
            break
    title_value = (title or inferred_title or "未命名脚本").strip()

    # Extract explicit blocks.
    blocks: list[dict[str, Any]] = []
    current_heading: dict[str, Any] | None = None
    current_lines: list[str] = []
    raw_lines: list[str] = []
    has_explicit_headings = any(_is_shot_heading(line) for line in lines)
    if has_explicit_headings:
        for line in lines:
            if _is_shot_heading(line):
                if current_heading is not None:
                    blocks.append({"heading": current_heading, "lines": current_lines, "raw": "\n".join(raw_lines)})
                current_heading = _heading_parse(line)
                inline_body = current_heading.get("inline_body") or ""
                current_lines = [inline_body] if inline_body else []
                raw_lines = [line]
            else:
                if current_heading is None:
                    if line.strip():
                        # Text before the first explicit shot: keep as a plain
                        # block only up to a generous limit; usually a note.
                        warnings.append(f"忽略首个分镜标题之前的说明文字：{line.strip()[:40]}")
                    continue
                current_lines.append(line)
                raw_lines.append(line)
        if current_heading is not None:
            blocks.append({"heading": current_heading, "lines": current_lines, "raw": "\n".join(raw_lines)})
    else:
        if split_mode == "line":
            for line in lines:
                cleaned = _clean_plain_line(line)
                if cleaned:
                    blocks.append({"heading": {}, "lines": [cleaned], "raw": line})
        elif split_mode == "paragraph":
            for para in re.split(r"\n\s*\n+", "\n".join(lines)):
                cleaned = "\n".join(_clean_plain_line(x) for x in para.splitlines() if _clean_plain_line(x))
                if cleaned:
                    blocks.append({"heading": {}, "lines": [cleaned], "raw": para})
        else:
            # Auto: paragraphs first; inside a multi-sentence paragraph split
            # on sentence-ending punctuation. Single-sentence paragraphs stay
            # intact. When there are no blank lines, every non-empty line is
            # a paragraph, which matches how most narration scripts are typed.
            paragraphs = [p for p in re.split(r"\n\s*\n+", "\n".join(lines)) if p.strip()]
            if len(paragraphs) == 1 and len([x for x in lines if x.strip()]) > 1:
                # Narration is often typed one sentence per line without blank
                # lines. Treat those lines as separate beats in auto mode.
                paragraphs = [x for x in lines if x.strip()]
            for para in paragraphs:
                cleaned_lines = [_clean_plain_line(x) for x in para.splitlines() if _clean_plain_line(x)]
                joined = " ".join(cleaned_lines) if len(cleaned_lines) <= 1 else " ".join(cleaned_lines)
                if not joined:
                    continue
                if split_mode == "auto":
                    # Auto mode extracts every distinct beat: split multi-line
                    # paragraphs by line, then by sentence-ending punctuation.
                    pieces: list[str] = []
                    for line_text in cleaned_lines:
                        pieces.extend(_split_sentences(line_text) or [line_text])
                    for piece in pieces:
                        blocks.append({"heading": {}, "lines": [piece], "raw": piece})
                elif split_mode == "sentence":
                    pieces = _split_sentences(joined) or [joined]
                    for piece in pieces:
                        blocks.append({"heading": {}, "lines": [piece], "raw": piece})
                else:
                    blocks.append({"heading": {}, "lines": [joined], "raw": para})
    if not blocks:
        raise PreCutError("没有从脚本里识别到任何镜头。请检查脚本内容，或尝试 --split-mode paragraph / line。")

    shots: list[dict[str, Any]] = []
    for index, block in enumerate(blocks, start=1):
        heading_info = block["heading"]
        body = "\n".join(block["lines"]).strip()
        raw = block.get("raw") or body
        notes: list[str] = list([])
        duration: float | None = heading_info.get("duration")
        duration_source = "explicit_heading" if duration is not None else "unset"
        keywords = list(heading_info.get("keywords") or [])
        # Timestamp prefix line(s).
        body_lines = body.splitlines()
        if body_lines:
            # A body line sometimes repeats the shot number of its heading;
            # strip it so the same shot is not spelled twice.
            expected_number = _marker_number(heading_info.get("marker") or heading_info.get("shot_number"))
            body_marker, body_remainder = _parse_line_shot_marker(body_lines[0])
            if body_marker and body_remainder and expected_number is not None and _marker_number(body_marker) == expected_number:
                body_lines[0] = body_remainder
                body = "\n".join(body_lines).strip()
        if body_lines:
            ts_dur, remainder = _parse_timestamp_prefix(body_lines[0].strip())
            if ts_dur is not None:
                if duration is None:
                    duration = ts_dur
                    duration_source = "explicit_timestamp"
                    notes.append(f"时间码给出 {ts_dur:g}s")
                body_lines[0] = remainder
                body = "\n".join(body_lines).strip()
        # A standalone metadata/duration/keyword line anywhere in the body.
        cleaned_lines: list[str] = []
        for line in body.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            whole_dur = re.fullmatch(
                r"(?:[\[(（【]\s*)?(?:时长|duration|dur)\s*[:：=]?\s*(\d+(?:\.\d+)?)\s*(?:s|秒|sec|seconds?)?\s*(?:[\])）】])?",
                stripped,
                re.IGNORECASE,
            )
            if whole_dur:
                if duration is None:
                    duration = float(whole_dur.group(1))
                    duration_source = "explicit_metadata"
                    notes.append(f"元数据行给出 {duration:g}s")
                continue
            whole_keywords = re.fullmatch(r"(?:关键词|关键字|tags?|keywords?)\s*[:：]\s*(.+)", stripped, re.IGNORECASE)
            if whole_keywords:
                keywords.extend(_split_keywords(whole_keywords.group(1)))
                continue
            cleaned_lines.append(line)
        body = "\n".join(cleaned_lines).strip()
        explicit_kw, body = _extract_keywords_from_block(body)
        keywords.extend(explicit_kw)
        dur2, body, duration_notes = _extract_duration_and_clean(body)
        notes.extend(duration_notes)
        if dur2 is not None:
            if duration is None:
                duration = dur2
                duration_source = "explicit_inline"
            else:
                notes.append("脚本文本中另有内联时长，采用标题/元数据时长")
        # Also allow heading to carry inline keyword metadata that was not
        # separated by a pipe, e.g. "镜头1：清晨 城市 关键词：日出".
        heading = heading_info.get("heading") or ""
        if not heading:
            # Make a heading from the first clause without leaking an explicit
            # keyword marker into it.
            base = body or block.get("raw") or "新镜头"
            heading = ""
        if not body and not heading:
            continue
        if not body:
            body = heading_info.get("heading") or "空镜头"
        # Remove a heading echoed at the start of the body ("清晨的城市：城市在晨光里醒来。").
        if heading and len(heading) >= 2:
            echo = re.match(r"^" + re.escape(heading) + r"\s*[：:|｜\-—]\s*(.+)$", body)
            if echo and echo.group(1).strip():
                body = echo.group(1).strip()
        shot = _make_shot(
            len(shots) + 1,
            heading=heading,
            text=body,
            keywords=keywords,
            duration=duration,
            duration_source=duration_source if duration is not None else "unset",
            notes=notes,
            raw=raw,
            default_duration=default_duration,
            chars_per_second=chars_per_second,
            marker=heading_info.get("marker"),
            shot_number=heading_info.get("shot_number"),
        )
        shots.append(shot)
    if not shots:
        raise PreCutError("脚本拆解后没有有效镜头。")
    shots = _dedupe_shots(shots, warnings)
    for shot in shots:
        if not shot["text"].strip():
            warnings.append(f"{shot['id']} 文案为空，请手动补充。")
    return {
        "schema_version": 1,
        "tool": "PreCut",
        "title": title_value,
        "parsed_at": now_iso(),
        "split_mode": split_mode,
        "default_duration": default_duration,
        "warnings": warnings,
        "shots": shots,
    }


def load_script_file(path: Path) -> str:
    path = Path(path).expanduser().resolve()
    if not path.is_file():
        raise PreCutError(f"脚本文件不存在：{path}")
    data = path.read_bytes()
    for encoding in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise PreCutError(f"无法读取脚本编码（尝试 UTF-8 / GB18030）：{path}")


def write_script(
    project_dir: Path,
    text: str,
    *,
    title: str | None = None,
    default_duration: float | None = None,
    split_mode: str = "auto",
    source_path: Path | None = None,
    chars_per_second: float = 4.2,
) -> dict[str, Any]:
    project_dir = Path(project_dir).resolve()
    project = ensure_project(project_dir)
    script = parse_script(
        text,
        title=title,
        default_duration=default_duration,
        split_mode=split_mode,
        chars_per_second=chars_per_second,
    )
    if source_path:
        script["source_file"] = str(Path(source_path).resolve())
    write_text(project_dir / "script_original.md", text)
    write_json(project_dir / "script.json", script)
    project["updated_at"] = now_iso()
    write_json(project_dir / "project.json", project)
    return script


def load_script(project_dir: Path) -> dict[str, Any]:
    path = Path(project_dir) / "script.json"
    if not path.is_file():
        raise PreCutError("尚未生成 script.json；请先运行 precut script --file <脚本>。")
    return json.loads(path.read_text(encoding="utf-8-sig"))
