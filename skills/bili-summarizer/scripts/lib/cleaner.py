"""Clean raw subtitle files (.srt / .vtt / .json3 / .bcc) into compact timestamped text."""

from __future__ import annotations

import html
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

TIMECODE_LINE_RE = re.compile(
    r"(?:(\d{1,2}):)?(\d{2}):(\d{2})[.,](\d{1,3})\s*-->\s*(?:(\d{1,2}):)?(\d{2}):(\d{2})[.,](\d{1,3})"
)
# Narrowly strip HTML/VTT/ASS subtitle markup without deleting code generics (List<T>) or JSON braces ({k: v})
TAG_RE = re.compile(
    r"</?(?:i|b|u|s|font|c|v|lang|ruby|rt|span|br|p|div)\b[^>]*>"
    r"|<\d{1,2}:\d{2}(?::\d{2})?(?:\.\d{1,3})?>"
    r"|\{\\[^}]+\}",
    re.IGNORECASE,
)
WHITESPACE_RE = re.compile(r"\s+")


@dataclass
class Cue:
    start_sec: float
    text: str


def _hms_to_seconds(hours: str | None, minutes: str, seconds: str, millis: str) -> float:
    h = int(hours) if hours else 0
    m = int(minutes)
    s = int(seconds)
    ms = int(millis.ljust(3, "0")[:3])
    return h * 3600 + m * 60 + s + ms / 1000.0


def format_timestamp(seconds: float) -> str:
    total = max(0, int(seconds))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def _clean_cue_text(raw: str) -> str:
    text = html.unescape(raw)
    text = TAG_RE.sub("", text)
    text = text.replace("\u200b", "").replace("\ufeff", "")
    text = WHITESPACE_RE.sub(" ", text).strip()
    return text


def _parse_srt_or_vtt(content: str) -> list[Cue]:
    cues: list[Cue] = []
    lines = content.splitlines()
    i = 0
    total = len(lines)

    while i < total:
        line = lines[i].strip()
        match = TIMECODE_LINE_RE.search(line)
        if not match:
            i += 1
            continue

        start_sec = _hms_to_seconds(
            match.group(1), match.group(2), match.group(3), match.group(4)
        )
        i += 1
        text_parts: list[str] = []
        while i < total and lines[i].strip() != "":
            # Skip NOTE / style lines in VTT or numeric index immediately preceding the next SRT timecode
            candidate = lines[i].strip()
            if TIMECODE_LINE_RE.search(candidate):
                break
            if candidate.isdigit() and i + 1 < total and TIMECODE_LINE_RE.search(lines[i + 1].strip()):
                i += 1
                break
            text_parts.append(candidate)
            i += 1

        cleaned = _clean_cue_text(" ".join(text_parts))
        if cleaned:
            cues.append(Cue(start_sec=start_sec, text=cleaned))

    return cues


def _parse_json_subtitle(content: str) -> list[Cue]:
    data = json.loads(content)
    cues: list[Cue] = []

    # Bilibili BCC JSON format: {"body": [{"from": 1.2, "to": 3.4, "content": "..."}]}
    if isinstance(data, dict) and isinstance(data.get("body"), list):
        for item in data["body"]:
            if not isinstance(item, dict):
                continue
            start = float(item.get("from", 0.0))
            cleaned = _clean_cue_text(str(item.get("content", "")))
            if cleaned:
                cues.append(Cue(start_sec=start, text=cleaned))
        return cues

    # YouTube/yt-dlp json3 format: {"events": [{"tStartMs": 1200, "segs": [{"utf8": "..."}]}]}
    if isinstance(data, dict) and isinstance(data.get("events"), list):
        for event in data["events"]:
            if not isinstance(event, dict) or not event.get("segs"):
                continue
            start = float(event.get("tStartMs", 0)) / 1000.0
            joined = "".join(str(seg.get("utf8", "")) for seg in event["segs"] if isinstance(seg, dict))
            cleaned = _clean_cue_text(joined)
            if cleaned:
                cues.append(Cue(start_sec=start, text=cleaned))
        return cues

    return cues


def _parse_ass(content: str) -> list[Cue]:
    cues: list[Cue] = []
    for line in content.splitlines():
        if not line.startswith("Dialogue:"):
            continue
        # Dialogue: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text
        parts = line.split(",", 9)
        if len(parts) < 10:
            continue
        start_str = parts[1].strip()
        m = re.match(r"(\d+):(\d{2}):(\d{2})\.(\d{2})", start_str)
        if not m:
            continue
        start_sec = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3)) + int(m.group(4)) / 100.0
        raw_text = parts[9].replace("\\N", " ").replace("\\n", " ")
        cleaned = _clean_cue_text(raw_text)
        if cleaned:
            cues.append(Cue(start_sec=start_sec, text=cleaned))
    return cues


def _dedupe_cues(cues: list[Cue]) -> list[Cue]:
    """Remove duplicate consecutive lines and rolling-caption prefixes."""
    deduped: list[Cue] = []
    for cue in cues:
        if not deduped:
            deduped.append(cue)
            continue
        prev = deduped[-1]
        if cue.text == prev.text:
            continue
        # Handle rolling auto-captions where the next cue extends the previous one
        if cue.text.startswith(prev.text) and (cue.start_sec - prev.start_sec) < 5.0:
            deduped[-1] = Cue(start_sec=prev.start_sec, text=cue.text)
            continue
        deduped.append(cue)
    return deduped


def _join_texts(texts: list[str]) -> str:
    """Join Chinese/English subtitle snippets naturally without awkward double spaces."""
    if not texts:
        return ""
    result = texts[0]
    for nxt in texts[1:]:
        if not nxt:
            continue
        last_ch = result[-1]
        first_ch = nxt[0]
        # Add a space when joining ASCII alphanumerics; use Chinese comma/space otherwise
        if last_ch.isascii() and last_ch.isalnum() and first_ch.isascii() and first_ch.isalnum():
            result += " " + nxt
        elif last_ch in "。！？.!?；;，,：:、”》）】」』":
            result += nxt
        elif not last_ch.isascii() and not first_ch.isascii():
            result += "，" + nxt
        else:
            result += " " + nxt
    return result


def clean_subtitle_file(
    subtitle_path: Path,
    timestamp_interval: int = 30,
) -> tuple[str, dict[str, Any]]:
    """Parse and clean a raw subtitle file into sparse-timestamped transcript text.

    Args:
        subtitle_path: Path to raw .srt / .vtt / .json3 / .bcc / .ass file.
        timestamp_interval: Minimum seconds between emitted ``[MM:SS]`` markers.

    Returns:
        (cleaned_transcript_text, stats_dict)
    """
    content = subtitle_path.read_text(encoding="utf-8", errors="replace")
    suffix = subtitle_path.suffix.lower()

    if suffix in {".json", ".json3", ".bcc"}:
        cues = _parse_json_subtitle(content)
    elif suffix in {".ass", ".ssa"}:
        cues = _parse_ass(content)
    else:
        cues = _parse_srt_or_vtt(content)

    cues = _dedupe_cues(cues)
    if not cues:
        raise ValueError(f"字幕文件解析结果为空: {subtitle_path}")

    blocks: list[str] = []
    bucket_start = cues[0].start_sec
    bucket_texts: list[str] = []

    for cue in cues:
        if bucket_texts and (cue.start_sec - bucket_start) >= max(5, timestamp_interval):
            blocks.append(f"[{format_timestamp(bucket_start)}] {_join_texts(bucket_texts)}")
            bucket_start = cue.start_sec
            bucket_texts = [cue.text]
        else:
            bucket_texts.append(cue.text)

    if bucket_texts:
        blocks.append(f"[{format_timestamp(bucket_start)}] {_join_texts(bucket_texts)}")

    transcript = "\n\n".join(blocks) + "\n"
    stats = {
        "source_file": subtitle_path.name,
        "raw_cues": len(cues),
        "blocks": len(blocks),
        "char_count": len(transcript),
        "timestamp_interval": timestamp_interval,
    }
    return transcript, stats
