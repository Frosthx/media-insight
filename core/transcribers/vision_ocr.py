"""macOS Vision Framework OCR visual-track extractor with multi-language & ASR-delta filtering.

Extracts hardcoded subtitles and on-screen overlay text (PPTs, flower-text, manga panels,
comparison tables) from videos using Apple's native Vision Framework (VNRecognizeTextRequest)
compiled as a lightweight Swift binary on Apple Silicon.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from collections import Counter
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Callable, Optional

from core.media_cache import default_media_cache_dir, get_or_download_media, media_cache_key

from .mlx_asr import ensure_brew_in_path, ensure_ffmpeg

SWIFT_SOURCE = Path(__file__).resolve().parent / "vision_ocr.swift"
VIDEO_EXTS = {".mp4", ".mkv", ".webm", ".flv", ".mov", ".m4v"}
_BUILD_LOCK = threading.Lock()

CJK_RE = re.compile(r"[\u4e00-\u9fff]")
KANA_RE = re.compile(r"[\u3040-\u30ff]")
LATIN_RE = re.compile(r"[A-Za-z]")
NORM_RE = re.compile(r"[^\u4e00-\u9fff\u3040-\u30ffA-Za-z0-9]+")
TS_LINE_RE = re.compile(r"^\[(\d{2}):(\d{2})(?::(\d{2}))?\]\s*(.*)$")

# Bilibili / common video player watermarks & UI chrome to ignore
WATERMARK_EXACT = {
    "bilibili",
    "哔哩哔哩",
    "一键三连",
    "点赞",
    "投币",
    "收藏",
    "转发",
    "关注",
    "已关注",
    "分享",
}


def _format_mmss(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def _norm_text(text: str) -> str:
    return NORM_RE.sub("", text).lower()


def _char_similarity(a: str, b: str) -> float:
    na, nb = _norm_text(a), _norm_text(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    return SequenceMatcher(None, na, nb).ratio()


def _containment_ratio(needle: str, haystack: str) -> float:
    """Fraction of normalized characters in `needle` matched inside `haystack`."""
    n = _norm_text(needle)
    h = _norm_text(haystack)
    if not n or not h:
        return 0.0
    if n in h:
        return 1.0
    # Use longest-common-subsequence matching blocks for ordered overlap
    sm = SequenceMatcher(None, n, h)
    matched = sum(block.size for block in sm.get_matching_blocks())
    return matched / len(n)


def _classify_script(text: str) -> str:
    cjk = len(CJK_RE.findall(text))
    kana = len(KANA_RE.findall(text))
    latin = len(LATIN_RE.findall(text))
    if kana >= 2:
        return "ja"
    if cjk >= 2 or (cjk >= 1 and latin <= 3):
        return "zh"
    if latin >= 3:
        return "en"
    return "other"


def ensure_vision_ocr_binary() -> Path:
    """Compile vision_ocr.swift into a cached native macOS binary if needed."""
    bin_dir = Path(
        os.getenv("MEDIA_INSIGHT_DATA_DIR", "~/.local/share/media-insight")
    ).expanduser().resolve() / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    binary = bin_dir / "vision-ocr"

    with _BUILD_LOCK:
        if binary.is_file() and binary.stat().st_mtime >= SWIFT_SOURCE.stat().st_mtime:
            return binary

        swiftc = shutil.which("swiftc")
        if not swiftc:
            raise RuntimeError("未找到 swiftc（需 macOS Command Line Tools）来编译 Vision OCR 引擎。")

        tmp_bin = bin_dir / f".vision-ocr.tmp.{os.getpid()}"
        try:
            proc = subprocess.run(
                [swiftc, "-O", str(SWIFT_SOURCE), "-o", str(tmp_bin)],
                capture_output=True,
                text=True,
                timeout=120,
            )
        except subprocess.TimeoutExpired as exc:
            tmp_bin.unlink(missing_ok=True)
            raise RuntimeError("编译 Vision OCR 超时 (>120s)。") from exc
        if proc.returncode != 0:
            tmp_bin.unlink(missing_ok=True)
            raise RuntimeError(f"编译 Vision OCR 失败:\n{(proc.stderr or proc.stdout).strip()}")
        tmp_bin.replace(binary)
        return binary


def download_video_for_ocr(
    url: str,
    task_dir: Path,
    cookies: Optional[str] = None,
    cookies_from_browser: Optional[str] = None,
    cache_dir: Optional[Path] = None,
    bvid: Optional[str] = None,
    part: int = 1,
) -> tuple[Path, bool]:
    """Acquire lightweight 360p-720p video stream via shared single-flight media cache."""
    ensure_brew_in_path()
    yt_dlp = shutil.which("yt-dlp")
    if not yt_dlp:
        raise RuntimeError("未找到 yt-dlp，无法下载视频流。")

    target_cache_dir = cache_dir or default_media_cache_dir()
    key = media_cache_key(bvid=bvid, part=part, fallback_url=url)

    def _download(staging_dir: Path) -> Path:
        fmt_selector = (
            "bv[height<=720][height>=360][vcodec^=avc][url!*=mcdn.bilivideo.cn]"
            "/bv[height<=720][height>=360][url!*=mcdn.bilivideo.cn]"
            "/bv[height<=720][url!*=mcdn.bilivideo.cn]"
            "/bv[height<=720][height>=360]"
            "/bv[height<=720]/b[height<=720]/worst"
        )
        base_cmd = [
            yt_dlp,
            "-4",
            "--socket-timeout",
            "20",
            "--retries",
            "3",
            "--fragment-retries",
            "3",
            "-f",
            fmt_selector,
            "--no-playlist",
            "--no-warnings",
            "--output",
            str(staging_dir / "video.%(ext)s"),
        ]
        if cookies and Path(cookies).expanduser().is_file():
            base_cmd.extend(["--cookies", str(Path(cookies).expanduser())])
        elif cookies_from_browser and cookies_from_browser.lower() not in {"none", "off", "false"}:
            base_cmd.extend(["--cookies-from-browser", cookies_from_browser])
        base_cmd.extend(["--", url])

        last_err = ""
        for attempt in range(2):
            for stale in staging_dir.glob("video.*"):
                stale.unlink(missing_ok=True)
            try:
                proc = subprocess.run(base_cmd, capture_output=True, text=True, timeout=600)
            except subprocess.TimeoutExpired:
                last_err = "yt-dlp 下载低清视频流超时 (>600s)"
                if attempt == 0:
                    continue
                break
            candidates = [
                p
                for p in staging_dir.glob("video.*")
                if p.is_file()
                and p.suffix.lower() in VIDEO_EXTS
                and not p.name.endswith(".part")
                and p.stat().st_size > 0
            ]
            if proc.returncode == 0 and candidates:
                candidates.sort(key=lambda p: p.stat().st_size, reverse=True)
                return candidates[0]
            last_err = (proc.stderr or proc.stdout).strip() or f"exit={proc.returncode}"
            if attempt == 0 and ("timed out" in last_err.lower() or "mcdn" in last_err.lower()):
                continue
            break

        raise RuntimeError(f"yt-dlp 下载低清视频流失败:\n{last_err}")

    return get_or_download_media(
        cache_dir=target_cache_dir,
        cache_key=key,
        kind="video",
        valid_exts=VIDEO_EXTS,
        downloader=_download,
    )


def _parse_transcript_windows(transcript_path: Optional[Path]) -> list[tuple[float, str]]:
    """Parse cleaned transcript.txt into (timestamp_seconds, text) blocks."""
    if not transcript_path or not transcript_path.is_file():
        return []
    blocks: list[tuple[float, str]] = []
    cur_ts = 0.0
    cur_lines: list[str] = []
    for raw in transcript_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line:
            continue
        m = TS_LINE_RE.match(line)
        if m:
            if cur_lines:
                blocks.append((cur_ts, " ".join(cur_lines)))
                cur_lines = []
            p1, p2, p3, rest = m.groups()
            if p3 is not None:
                cur_ts = int(p1) * 3600 + int(p2) * 60 + int(p3)
            else:
                cur_ts = int(p1) * 60 + int(p2)
            if rest.strip():
                cur_lines.append(rest.strip())
        else:
            cur_lines.append(line)
    if cur_lines:
        blocks.append((cur_ts, " ".join(cur_lines)))
    return blocks


def _transcript_around(blocks: list[tuple[float, str]], ts: float, window_sec: float = 16.0) -> str:
    if not blocks:
        return ""
    matched = [txt for b_ts, txt in blocks if abs(b_ts - ts) <= window_sec]
    if not matched:
        # Fallback: nearest preceding block (transcript.txt timestamps are every ~30s)
        prev = [txt for b_ts, txt in blocks if b_ts <= ts]
        if prev:
            matched.append(prev[-1])
        nxt = [txt for b_ts, txt in blocks if b_ts > ts]
        if nxt:
            matched.append(nxt[0])
    return " ".join(matched)


def _group_observations_into_lines(obs_list: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group OCR boxes sharing roughly the same horizontal baseline into lines."""
    if not obs_list:
        return []
    # Sort top-to-bottom (higher y first in Vision coordinates), then left-to-right
    sorted_obs = sorted(obs_list, key=lambda o: (-float(o["y"]), float(o["x"])))
    rows: list[list[dict[str, Any]]] = []
    for o in sorted_obs:
        cy = float(o["y"]) + float(o["h"]) * 0.5
        placed = False
        for row in rows:
            rcy = sum(float(x["y"]) + float(x["h"]) * 0.5 for x in row) / len(row)
            if abs(cy - rcy) <= max(0.032, float(o["h"]) * 0.65):
                row.append(o)
                placed = True
                break
        if not placed:
            rows.append([o])

    lines: list[dict[str, Any]] = []
    for row in rows:
        row.sort(key=lambda o: float(o["x"]))
        text = " ".join(str(o["text"]).strip() for o in row if str(o["text"]).strip())
        avg_conf = sum(float(o["conf"]) for o in row) / len(row)
        avg_y = sum(float(o["y"]) + float(o["h"]) * 0.5 for o in row) / len(row)
        lines.append({
            "text": text,
            "conf": avg_conf,
            "y": avg_y,
            "script": _classify_script(text),
        })
    return lines


def _looks_like_vertical_manga_noise(text: str, conf: float) -> bool:
    """Filter garbled horizontal reads of vertical Japanese/Chinese manga speech bubbles."""
    tokens = [t for t in text.split() if t]
    # Vertical bubbles scanned horizontally often produce many 1-3 char CJK fragments separated by spaces
    if len(tokens) >= 3:
        short_cjk = sum(1 for t in tokens if len(_norm_text(t)) <= 3 and CJK_RE.search(t))
        if short_cjk >= 3 and short_cjk / len(tokens) >= 0.7 and conf < 0.82:
            return True
    if conf < 0.65 and len(_norm_text(text)) <= 10 and not any(p in text for p in ("：", ":", "《", "※", "年", "月", "%")):
        return True
    return False


def _extract_frame_bands(
    obs_list: list[dict[str, Any]],
    watermarks: set[str],
) -> tuple[str, list[str]]:
    """Split a frame's OCR observations into (bottom_subtitle_text, overlay_lines)."""
    bottom_raw: list[dict[str, Any]] = []
    overlay_raw: list[dict[str, Any]] = []
    for o in obs_list:
        txt = str(o.get("text") or "").strip()
        nt = _norm_text(txt)
        if len(nt) < 2 or nt in watermarks or nt in WATERMARK_EXACT:
            continue
        cy = float(o.get("y") or 0.0) + float(o.get("h") or 0.0) * 0.5
        if cy < 0.28:
            bottom_raw.append(o)
        else:
            # Skip tall vertical single-column boxes (typical vertical manga bubbles)
            w = float(o.get("w") or 0.0)
            h = float(o.get("h") or 0.0)
            if w > 0 and h > w * 1.45 and len(nt) <= 12:
                continue
            overlay_raw.append(o)

    # Bottom subtitle zone: prefer Chinese lines when multi-language subtitles coexist
    bottom_lines = _group_observations_into_lines(bottom_raw)
    has_zh = any(line["script"] == "zh" for line in bottom_lines)
    if has_zh:
        kept_bottom = [line["text"] for line in bottom_lines if line["script"] == "zh"]
    else:
        kept_bottom = [line["text"] for line in bottom_lines if len(_norm_text(line["text"])) >= 3]
    bottom_text = " ".join(kept_bottom).strip()

    # Overlay zone (flower-text / PPT / manga captions / comparison charts)
    overlay_lines_grouped = _group_observations_into_lines(overlay_raw)
    overlays: list[str] = []
    for line in overlay_lines_grouped:
        nt = _norm_text(line["text"])
        if len(nt) < 4:
            continue
        if line["conf"] < 0.55 and len(nt) < 6:
            continue
        if _looks_like_vertical_manga_noise(line["text"], float(line["conf"])):
            continue
        overlays.append(line["text"])

    return bottom_text, overlays


def _merge_temporal_entries(raw_entries: list[tuple[float, str]], sim_threshold: float = 0.78) -> list[tuple[float, str]]:
    """Merge consecutive duplicate or near-duplicate timestamped texts using rolling last-seen time."""
    # Track (first_ts, last_ts, text) so static slides/captions lasting 20s+ merge into a single entry
    merged: list[tuple[float, float, str]] = []
    for ts, txt in raw_entries:
        if not txt.strip():
            continue
        if merged:
            first_ts, last_ts, prev_txt = merged[-1]
            if ts - last_ts <= 8.0 and _char_similarity(prev_txt, txt) >= sim_threshold:
                best_txt = txt if len(_norm_text(txt)) > len(_norm_text(prev_txt)) else prev_txt
                merged[-1] = (first_ts, ts, best_txt)
                continue
        merged.append((ts, ts, txt))
    return [(first_ts, txt) for first_ts, _last_ts, txt in merged]


def _select_within_budget(
    combined: list[tuple[float, str, str]],
    max_chars: int = 8000,
) -> list[str]:
    """Format entries within ``max_chars``, uniformly downsampling full timeline if over budget."""
    formatted = [f"[{_format_mmss(ts)}] [{tag}] {txt}" for ts, tag, txt in combined]
    if not formatted:
        return []
    total_len = sum(len(line) + 1 for line in formatted)
    if total_len <= max_chars:
        return formatted

    # Estimate how many evenly spaced items fit inside max_chars (preserving start, middle, end)
    avg_len = max(20.0, total_len / len(formatted))
    target_n = max(1, min(len(formatted), int(max_chars / avg_len)))
    while target_n >= 1:
        if target_n == 1:
            picked = [formatted[0]]
        else:
            indices = sorted({round(i * (len(formatted) - 1) / (target_n - 1)) for i in range(target_n)})
            picked = [formatted[idx] for idx in indices]
        if sum(len(line) + 1 for line in picked) <= max_chars:
            return picked
        target_n = max(1, int(target_n * 0.85) if target_n > 10 else target_n - 1)
    return [formatted[0][:max_chars]]


def scan_video_ocr_raw(
    url: str,
    task_dir: Path,
    cookies: Optional[str] = None,
    cookies_from_browser: Optional[str] = None,
    cache_dir: Optional[Path] = None,
    bvid: Optional[str] = None,
    part: int = 1,
    interval_sec: float = 2.0,
    diff_threshold: float = 2.8,
    progress_cb: Optional[Callable[[str], None]] = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Phase A (parallelizable with ASR): acquire cached video, sample frames, run Vision OCR."""
    t0 = time.monotonic()
    ffmpeg = ensure_ffmpeg()
    vision_bin = ensure_vision_ocr_binary()

    from core.media_cache import hold_media_lease

    key = media_cache_key(bvid=bvid, part=part, fallback_url=url)
    tmp_dir = Path(tempfile.mkdtemp(prefix="ocr_frames_", dir=str(task_dir)))
    try:
        with hold_media_lease(key):
            if progress_cb:
                progress_cb("正在获取低清视频流用于画面 OCR...")
            video_path, cache_hit = download_video_for_ocr(
                url=url,
                task_dir=task_dir,
                cookies=cookies,
                cookies_from_browser=cookies_from_browser,
                cache_dir=cache_dir,
                bvid=bvid,
                part=part,
            )

            if progress_cb:
                hit_tag = "（命中本地缓存）" if cache_hit else ""
                progress_cb(f"正在按每 {interval_sec:.1f}s 抽取关键帧{hit_tag}...")
            fps_expr = f"1/{interval_sec}"
            try:
                ff_proc = subprocess.run(
                    [
                        ffmpeg,
                        "-hide_banner",
                        "-loglevel",
                        "error",
                        "-i",
                        str(video_path),
                        "-vf",
                        f"fps={fps_expr},scale=960:-2",
                        "-q:v",
                        "4",
                        str(tmp_dir / "frame_%06d.jpg"),
                    ],
                    capture_output=True,
                    text=True,
                    timeout=900,
                )
            except subprocess.TimeoutExpired as exc:
                raise RuntimeError("ffmpeg 抽帧超时 (>900s)。") from exc
            if ff_proc.returncode != 0:
                raise RuntimeError(f"ffmpeg 抽帧失败:\n{(ff_proc.stderr or ff_proc.stdout).strip()}")

        frame_files = sorted(tmp_dir.glob("frame_*.jpg"))
        if not frame_files:
            raise RuntimeError("ffmpeg 未抽取到任何视频帧。")

        if progress_cb:
            progress_cb(f"正在通过 macOS Vision 识别 {len(frame_files)} 帧画面文字...")
        raw_json_path = tmp_dir / "ocr_raw.json"
        ocr_timeout = max(600, min(2400, len(frame_files)))
        try:
            ocr_proc = subprocess.run(
                [str(vision_bin), str(tmp_dir), str(raw_json_path), str(diff_threshold)],
                capture_output=True,
                text=True,
                timeout=ocr_timeout,
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f"macOS Vision OCR 执行超时 (>{ocr_timeout}s)。") from exc
        if ocr_proc.returncode != 0:
            raise RuntimeError(
                f"macOS Vision OCR 执行失败:\n{(ocr_proc.stderr or ocr_proc.stdout).strip()}"
            )

        frame_results: list[dict[str, Any]] = json.loads(raw_json_path.read_text(encoding="utf-8"))
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    return frame_results, {
        "video_cache_hit": cache_hit,
        "interval_sec": interval_sec,
        "scan_elapsed_seconds": round(time.monotonic() - t0, 2),
    }


def build_ocr_notes_from_frames(
    frame_results: list[dict[str, Any]],
    task_dir: Path,
    transcript_path: Optional[Path] = None,
    interval_sec: float = 2.0,
    scan_meta: Optional[dict[str, Any]] = None,
) -> tuple[Path, dict[str, Any]]:
    """Phase B (<0.1s): multi-lang & watermark filtering + ASR-delta merge into ocr_notes.txt."""
    t0 = time.monotonic()
    total_frames = len(frame_results)
    ocr_scanned = sum(1 for f in frame_results if not f.get("skipped"))

    # 1. Detect static watermarks / channel logos appearing across >=30% of frames
    norm_freq: Counter[str] = Counter()
    for fr in frame_results:
        seen_in_frame: set[str] = set()
        for o in fr.get("obs") or []:
            nt = _norm_text(str(o.get("text") or ""))
            if len(nt) >= 2:
                seen_in_frame.add(nt)
        for nt in seen_in_frame:
            norm_freq[nt] += 1

    watermark_threshold = max(8, int(total_frames * 0.30))
    watermarks = {nt for nt, cnt in norm_freq.items() if cnt >= watermark_threshold}

    # 2. Extract bottom subtitles & screen overlays with timestamps
    raw_bottom: list[tuple[float, str]] = []
    raw_overlays: list[tuple[float, str]] = []
    for idx, fr in enumerate(frame_results):
        ts = idx * interval_sec
        bottom_txt, overlay_list = _extract_frame_bands(fr.get("obs") or [], watermarks)
        if bottom_txt:
            raw_bottom.append((ts, bottom_txt))
        if overlay_list:
            raw_overlays.append((ts, " | ".join(overlay_list[:3])))

    merged_bottom = _merge_temporal_entries(raw_bottom, sim_threshold=0.78)
    merged_overlays = _merge_temporal_entries(raw_overlays, sim_threshold=0.72)

    # Save full merged bottom OCR for diagnostics / fallback when ASR is empty
    full_lines = [f"[{_format_mmss(ts)}] {txt}" for ts, txt in merged_bottom]
    (task_dir / "ocr_bottom_full.txt").write_text("\n".join(full_lines) + "\n", encoding="utf-8")

    # 3. Delta-filter against existing transcript.txt (avoid duplicating spoken lines)
    transcript_blocks = _parse_transcript_windows(transcript_path)
    has_transcript = bool(transcript_blocks)

    delta_bottom: list[tuple[float, str]] = []
    for ts, txt in merged_bottom:
        if len(_norm_text(txt)) < 4:
            continue
        if has_transcript:
            asr_ctx = _transcript_around(transcript_blocks, ts, window_sec=22.0)
            if _containment_ratio(txt, asr_ctx) >= 0.72:
                continue
        delta_bottom.append((ts, txt))

    delta_overlays: list[tuple[float, str]] = []
    recent_overlay_norms: list[tuple[float, str]] = []
    for ts, txt in merged_overlays:
        nt = _norm_text(txt)
        if len(nt) < 5:
            continue
        # Prune stale entries older than 35s to keep dedup O(1) amortized
        recent_overlay_norms = [(rts, rnt) for rts, rnt in recent_overlay_norms if ts - rts <= 35.0]
        if any(_char_similarity(nt, rnt) >= 0.70 for _rts, rnt in recent_overlay_norms):
            continue
        if has_transcript:
            asr_ctx = _transcript_around(transcript_blocks, ts, window_sec=22.0)
            if _containment_ratio(txt, asr_ctx) >= 0.78:
                continue
        recent_overlay_norms.append((ts, nt))
        delta_overlays.append((ts, txt))

    # 4. Assemble concise ocr_notes.txt covering the FULL timeline (uniformly downsampled if >8000 chars)
    combined: list[tuple[float, str, str]] = []
    for ts, txt in delta_bottom:
        combined.append((ts, "硬字幕校对" if has_transcript else "画面字幕", txt))
    for ts, txt in delta_overlays:
        combined.append((ts, "画面文字", txt))
    combined.sort(key=lambda item: item[0])

    note_lines: list[str] = [
        "# 画面文字与硬字幕提取（macOS Vision OCR）",
        f"# 采样帧数: {total_frames}（实际识别 {ocr_scanned} 帧，已过滤静态水印 {len(watermarks)} 项）",
    ]
    if has_transcript:
        note_lines.append(
            "# 说明：已相对语音转写 transcript.txt 去除重复口播，仅保留专有名词差异、未念出的硬字幕、花字/PPT/漫画台词。"
        )
    else:
        note_lines.append("# 说明：视频缺少可用语音/字幕，以下为画面提取的字幕与文字内容。")
    note_lines.append("")

    selected_lines = _select_within_budget(combined, max_chars=8000)
    note_lines.extend(selected_lines)
    total_chars = sum(len(line) for line in selected_lines)
    kept_entries = len(selected_lines)

    ocr_notes_path = task_dir / "ocr_notes.txt"
    ocr_notes_path.write_text("\n".join(note_lines) + "\n", encoding="utf-8")

    scan_elapsed = float((scan_meta or {}).get("scan_elapsed_seconds") or 0.0)
    elapsed = round(scan_elapsed + (time.monotonic() - t0), 2)
    stats = {
        "total_frames": total_frames,
        "ocr_scanned_frames": ocr_scanned,
        "watermarks_filtered": len(watermarks),
        "bottom_sub_total": len(merged_bottom),
        "bottom_sub_delta": len(delta_bottom),
        "overlay_delta": len(delta_overlays),
        "kept_entries": kept_entries,
        "char_count": total_chars,
        "video_cache_hit": bool((scan_meta or {}).get("video_cache_hit", False)),
        "elapsed_seconds": elapsed,
    }
    return ocr_notes_path, stats


def extract_video_ocr(
    url: str,
    task_dir: Path,
    transcript_path: Optional[Path] = None,
    cookies: Optional[str] = None,
    cookies_from_browser: Optional[str] = None,
    cache_dir: Optional[Path] = None,
    bvid: Optional[str] = None,
    part: int = 1,
    interval_sec: float = 2.0,
    progress_cb: Optional[Callable[[str], None]] = None,
) -> tuple[Path, dict[str, Any]]:
    """Download/reuse low-res video, run macOS Vision OCR, deduplicate multi-lang & ASR overlap."""
    frame_results, scan_meta = scan_video_ocr_raw(
        url=url,
        task_dir=task_dir,
        cookies=cookies,
        cookies_from_browser=cookies_from_browser,
        cache_dir=cache_dir,
        bvid=bvid,
        part=part,
        interval_sec=interval_sec,
        progress_cb=progress_cb,
    )
    return build_ocr_notes_from_frames(
        frame_results=frame_results,
        task_dir=task_dir,
        transcript_path=transcript_path,
        interval_sec=interval_sec,
        scan_meta=scan_meta,
    )


def _extract_hardsub_line(obs_list: list[dict[str, Any]], watermarks: set[str]) -> str:
    """Extract clean subtitle text from a frame ALREADY cropped to the bottom subtitle band."""
    kept: list[dict[str, Any]] = []
    for o in obs_list:
        txt = str(o.get("text") or "").strip()
        nt = _norm_text(txt)
        if len(nt) < 2 or nt in watermarks or nt in WATERMARK_EXACT:
            continue
        conf = float(o.get("conf") or 0.0)
        if conf < 0.50 and len(nt) < 5:
            continue
        # Skip full-height narrow vertical artifacts in the cropped wide bottom strip
        # (normalized h is ~7x larger than pixel aspect in a 960x130 strip, so do NOT use h > w * 1.6)
        w = float(o.get("w") or 0.0)
        h = float(o.get("h") or 0.0)
        if h > 0.75 and 0 < w < 0.06 and len(nt) <= 10:
            continue
        kept.append(o)

    if not kept:
        return ""
    lines = _group_observations_into_lines(kept)
    has_zh = any(line["script"] == "zh" for line in lines)
    if has_zh:
        chosen = [line["text"] for line in lines if line["script"] == "zh"]
    else:
        chosen = [line["text"] for line in lines if len(_norm_text(line["text"])) >= 3]
    return " ".join(chosen).strip()


def _format_hardsub_transcript(
    merged_entries: list[tuple[float, str]],
    timestamp_interval: int = 30,
) -> str:
    """Format merged timestamped hardsub entries into standard transcript.txt layout."""
    if not merged_entries:
        return ""
    blocks: list[str] = []
    cur_ts: Optional[float] = None
    cur_parts: list[str] = []

    def _flush() -> None:
        if cur_ts is not None and cur_parts:
            blocks.append(f"[{_format_mmss(cur_ts)}] {' '.join(cur_parts)}")

    for ts, txt in merged_entries:
        clean = re.sub(r"\s+", " ", txt).strip()
        if not clean:
            continue
        if cur_ts is None:
            cur_ts = ts
            cur_parts = [clean]
            continue
        if (ts - cur_ts) >= max(5, int(timestamp_interval)) or sum(len(p) for p in cur_parts) >= 260:
            _flush()
            cur_ts = ts
            cur_parts = [clean]
        else:
            cur_parts.append(clean)
    _flush()
    return "\n\n".join(blocks).strip() + "\n"


def _run_vision_ocr_cmd(
    vision_bin: Path,
    frames_dir: Path,
    raw_json_path: Path,
    diff_threshold: float,
    timeout_sec: int,
    is_canceled: Optional[Callable[[], bool]] = None,
) -> list[dict[str, Any]]:
    """Run vision-ocr binary with cancellation polling and bounded timeout."""
    proc = subprocess.Popen(
        [str(vision_bin), str(frames_dir), str(raw_json_path), str(diff_threshold)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    start_mono = time.monotonic()
    try:
        while True:
            if is_canceled and is_canceled():
                proc.terminate()
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                raise RuntimeError("用户已中止画面 OCR 任务")
            try:
                proc.wait(timeout=0.4)
                break
            except subprocess.TimeoutExpired:
                if (time.monotonic() - start_mono) >= timeout_sec:
                    proc.kill()
                    raise RuntimeError(f"macOS Vision OCR 执行超时 (>{timeout_sec}s)。")
        out_txt, err_txt = proc.communicate(timeout=5)
        if proc.returncode != 0:
            raise RuntimeError(f"macOS Vision OCR 执行失败:\n{(err_txt or out_txt).strip()}")
        return json.loads(raw_json_path.read_text(encoding="utf-8"))
    finally:
        if proc.poll() is None:
            proc.kill()


def probe_video_hardsub(
    video_path: Path,
    duration_seconds: float,
    task_dir: Path,
    num_anchors: int = 14,
    burst_offset_sec: float = 3.0,
    bottom_ratio: float = 0.24,
    min_hit_ratio: float = 0.42,
    min_distinct_lines: int = 6,
    min_zh_anchors: int = 5,
    min_y_align: float = 0.75,
    is_canceled: Optional[Callable[[], bool]] = None,
) -> dict[str, Any]:
    """Fast (~3s) visual probe checking whether a video carries continuous bottom hardcoded subtitles.

    Samples ``num_anchors`` evenly spaced timestamps across 8%..92% of the video, grabbing a
    2-frame micro-burst ``(t, t + burst_offset_sec)`` at each anchor so brief inter-sentence
    pauses in documentaries do not cause false negatives. Requires both coverage and consistent
    vertical baseline alignment (``y_align``) to reject incidental UI/caption overlays.
    """
    t0 = time.monotonic()
    dur = float(duration_seconds or 0.0)
    if dur < 90.0 or not video_path.is_file():
        return {
            "has_hardsub": False,
            "reason": "too_short_or_missing",
            "anchors": 0,
            "samples": 0,
            "hits": 0,
            "zh_hits": 0,
            "distinct_lines": 0,
            "hit_ratio": 0.0,
            "y_align": 0.0,
            "elapsed_seconds": 0.0,
        }

    from concurrent.futures import ThreadPoolExecutor

    ffmpeg = ensure_ffmpeg()
    vision_bin = ensure_vision_ocr_binary()
    anchors = max(6, min(20, int(num_anchors)))
    start_t = dur * 0.08
    end_t = dur * 0.92
    step = (end_t - start_t) / max(1, anchors - 1)
    crop_y = round(1.0 - bottom_ratio, 4)
    vf = f"scale=960:-2,crop=iw:ih*{bottom_ratio:.3f}:0:ih*{crop_y:.3f}"
    offsets = (0.0, max(0.5, float(burst_offset_sec)))

    jobs: list[tuple[int, int, float]] = []
    for idx in range(anchors):
        ts = start_t + idx * step
        for sub_i, off in enumerate(offsets):
            jobs.append((idx, sub_i, min(max(0.0, dur - 1.0), ts + off)))

    tmp_dir = Path(tempfile.mkdtemp(prefix="hardsub_probe_", dir=str(task_dir)))
    try:
        def _grab_frame(job: tuple[int, int, float]) -> bool:
            if is_canceled and is_canceled():
                return False
            a_idx, sub_i, ts_val = job
            out_jpg = tmp_dir / f"probe_{a_idx:03d}_{sub_i}.jpg"
            proc = subprocess.run(
                [
                    ffmpeg,
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-ss",
                    f"{ts_val:.2f}",
                    "-i",
                    str(video_path),
                    "-frames:v",
                    "1",
                    "-vf",
                    vf,
                    "-q:v",
                    "4",
                    str(out_jpg),
                ],
                capture_output=True,
                text=True,
                timeout=20,
            )
            return proc.returncode == 0 and out_jpg.is_file() and out_jpg.stat().st_size > 0

        with ThreadPoolExecutor(max_workers=4) as pool:
            extracted = sum(1 for ok in pool.map(_grab_frame, jobs) if ok)

        if is_canceled and is_canceled():
            raise RuntimeError("用户已中止硬字幕探针")

        if extracted < anchors:
            return {
                "has_hardsub": False,
                "reason": "insufficient_probe_frames",
                "anchors": anchors,
                "samples": extracted,
                "hits": 0,
                "zh_hits": 0,
                "distinct_lines": 0,
                "hit_ratio": 0.0,
                "y_align": 0.0,
                "elapsed_seconds": round(time.monotonic() - t0, 2),
            }

        raw_json = tmp_dir / "probe_raw.json"
        frame_results = _run_vision_ocr_cmd(
            vision_bin=vision_bin,
            frames_dir=tmp_dir,
            raw_json_path=raw_json,
            diff_threshold=0.0,
            timeout_sec=60,
            is_canceled=is_canceled,
        )

        # Filter static watermarks appearing identically in >= 33% of distant probe frames
        norm_freq: Counter[str] = Counter()
        for fr in frame_results:
            seen: set[str] = set()
            for o in fr.get("obs") or []:
                nt = _norm_text(str(o.get("text") or ""))
                if len(nt) >= 2:
                    seen.add(nt)
            for nt in seen:
                norm_freq[nt] += 1
        wm_thresh = max(4, int(len(frame_results) * 0.33))
        watermarks = {nt for nt, cnt in norm_freq.items() if cnt >= wm_thresh}

        anchor_hit_map: dict[int, list[bool]] = {}
        distinct_zh: set[str] = set()
        zh_ys: list[float] = []

        for fr_idx, fr in enumerate(frame_results):
            stem = Path(str(fr.get("file") or "")).stem
            parts = stem.split("_")
            if len(parts) >= 3 and parts[1].isdigit():
                a_idx = int(parts[1])
            else:
                a_idx = fr_idx // len(offsets)
            obs_list = fr.get("obs") or []
            line = _extract_hardsub_line(obs_list, watermarks)
            nt = _norm_text(line)
            if len(nt) >= 4:
                slot = anchor_hit_map.setdefault(a_idx, [False, False])
                slot[0] = True
                if _classify_script(line) == "zh":
                    slot[1] = True
                    distinct_zh.add(nt)
                    for o in obs_list:
                        o_txt = str(o.get("text") or "").strip()
                        o_nt = _norm_text(o_txt)
                        if len(o_nt) >= 2 and o_nt not in watermarks and _classify_script(o_txt) == "zh":
                            zh_ys.append(float(o.get("y") or 0.0) + float(o.get("h") or 0.0) * 0.5)

        anchor_hits = sum(1 for hit, _ in anchor_hit_map.values() if hit)
        zh_anchors = sum(1 for _, zh in anchor_hit_map.values() if zh)
        hit_ratio = round(anchor_hits / max(1, anchors), 3)

        y_align = 0.0
        if zh_ys:
            ys_sorted = sorted(zh_ys)
            med_y = ys_sorted[len(ys_sorted) // 2]
            y_align = round(sum(1 for y in ys_sorted if abs(y - med_y) <= 0.14) / len(ys_sorted), 3)

        has_hardsub = (
            hit_ratio >= min_hit_ratio
            and zh_anchors >= min_zh_anchors
            and len(distinct_zh) >= min_distinct_lines
            and y_align >= min_y_align
        )
        return {
            "has_hardsub": has_hardsub,
            "reason": "matched" if has_hardsub else "low_coverage",
            "anchors": anchors,
            "samples": len(frame_results),
            "hits": anchor_hits,
            "zh_hits": zh_anchors,
            "distinct_lines": len(distinct_zh),
            "hit_ratio": hit_ratio,
            "y_align": y_align,
            "elapsed_seconds": round(time.monotonic() - t0, 2),
        }
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def extract_hardsub_transcript(
    video_path: Path,
    task_dir: Path,
    interval_sec: float = 1.5,
    timestamp_interval: int = 30,
    bottom_ratio: float = 0.24,
    diff_threshold: float = 2.0,
    progress_cb: Optional[Callable[[str], None]] = None,
    is_canceled: Optional[Callable[[], bool]] = None,
) -> tuple[Path, dict[str, Any]]:
    """Fast-track bottom-band Vision OCR producing full transcript.txt directly without ASR."""
    t0 = time.monotonic()
    ffmpeg = ensure_ffmpeg()
    vision_bin = ensure_vision_ocr_binary()
    crop_y = round(1.0 - bottom_ratio, 4)
    vf = f"fps=1/{interval_sec},scale=960:-2,crop=iw:ih*{bottom_ratio:.3f}:0:ih*{crop_y:.3f}"

    tmp_dir = Path(tempfile.mkdtemp(prefix="hardsub_ocr_", dir=str(task_dir)))
    try:
        if progress_cb:
            progress_cb(f"硬字幕快轨：正在按每 {interval_sec:.1f}s 抽取底部字幕带...")
        try:
            ff_proc = subprocess.run(
                [
                    ffmpeg,
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-i",
                    str(video_path),
                    "-vf",
                    vf,
                    "-q:v",
                    "4",
                    str(tmp_dir / "frame_%06d.jpg"),
                ],
                capture_output=True,
                text=True,
                timeout=900,
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("硬字幕快轨 ffmpeg 抽帧超时 (>900s)。") from exc
        if ff_proc.returncode != 0:
            raise RuntimeError(f"硬字幕快轨 ffmpeg 抽帧失败:\n{(ff_proc.stderr or ff_proc.stdout).strip()}")

        frame_files = sorted(tmp_dir.glob("frame_*.jpg"))
        if not frame_files:
            raise RuntimeError("硬字幕快轨未抽取到任何视频帧。")

        if progress_cb:
            progress_cb(f"硬字幕快轨：正在通过 macOS Vision 识别 {len(frame_files)} 帧底部字幕...")
        raw_json = tmp_dir / "hardsub_raw.json"
        ocr_timeout = max(600, min(2400, len(frame_files)))
        frame_results = _run_vision_ocr_cmd(
            vision_bin=vision_bin,
            frames_dir=tmp_dir,
            raw_json_path=raw_json,
            diff_threshold=diff_threshold,
            timeout_sec=ocr_timeout,
            is_canceled=is_canceled,
        )
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    total_frames = len(frame_results)
    ocr_scanned = sum(1 for f in frame_results if not f.get("skipped"))

    # Filter static watermarks appearing across >= 30% of frames
    norm_freq: Counter[str] = Counter()
    for fr in frame_results:
        seen_in_frame: set[str] = set()
        for o in fr.get("obs") or []:
            nt = _norm_text(str(o.get("text") or ""))
            if len(nt) >= 2:
                seen_in_frame.add(nt)
        for nt in seen_in_frame:
            norm_freq[nt] += 1
    watermark_threshold = max(8, int(total_frames * 0.30))
    watermarks = {nt for nt, cnt in norm_freq.items() if cnt >= watermark_threshold}

    raw_lines: list[tuple[float, str]] = []
    for idx, fr in enumerate(frame_results):
        ts = idx * interval_sec
        line = _extract_hardsub_line(fr.get("obs") or [], watermarks)
        if line and len(_norm_text(line)) >= 2:
            raw_lines.append((ts, line))

    merged_lines = _merge_temporal_entries(raw_lines, sim_threshold=0.78)
    full_lines = [f"[{_format_mmss(ts)}] {txt}" for ts, txt in merged_lines]
    (task_dir / "ocr_bottom_full.txt").write_text("\n".join(full_lines) + "\n", encoding="utf-8")

    transcript_text = _format_hardsub_transcript(merged_lines, timestamp_interval=timestamp_interval)
    transcript_path = task_dir / "transcript.txt"
    transcript_path.write_text(transcript_text, encoding="utf-8")

    char_count = sum(len(txt) for _, txt in merged_lines)
    elapsed = round(time.monotonic() - t0, 2)
    stats = {
        "total_frames": total_frames,
        "ocr_scanned_frames": ocr_scanned,
        "watermarks_filtered": len(watermarks),
        "entries": len(merged_lines),
        "char_count": char_count,
        "interval_sec": interval_sec,
        "elapsed_seconds": elapsed,
    }
    return transcript_path, stats
