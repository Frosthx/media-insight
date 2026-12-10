---
name: bili-summarizer
description: >-
  Fetch Bilibili video metadata and subtitles using yt-dlp, clean timestamps, and
  generate structured Markdown summaries using a configurable AI CLI
  (opencode, pi, or agy). Use when the user provides a Bilibili URL or BV ID and
  asks to summarize, take notes on, or analyze a Bilibili video.
---

# Bili Summarizer

A self-contained workflow that downloads Bilibili video metadata and subtitles via `yt-dlp`, cleans the transcript while preserving clickable timestamps, and delegates summarization to `opencode`, `pi`, or `agy` inside an isolated per-task directory.

## Analysis Mode

By default (`--prompt auto`), the workflow enriches video context (`context.json`: UP creator profile, recent works, video stats, tags, links, pinned & top comments) and runs an **adaptive deep-insight prompt** (`resources/prompts/auto.md`) that automatically adapts the outline structure to the video's style while always outputting:
- UP creator profile & recent trajectory
- Video data & community signals
- Fact-grounded timestamped summary
- Independent AI value evaluation & creator motivation breakdown (with evidence & confidence)
- Structured `insight.json` alongside `summary_auto.md`

Legacy templates (`default`, `lecture`, `podcast`, `quick`) remain available under `resources/prompts/` via `--prompt` if explicitly requested.

## Workflow

When triggered for a Bilibili URL or BV ID:

1. Use `--prompt auto` by default (or specify a legacy template / custom `.md` file path if explicitly requested).
2. Run the single entry script [summarize.py](./scripts/summarize.py) — do **not** manually re-implement subtitle downloading or summarize the raw transcript directly in the parent conversation:

```bash
uv run skills/bili-summarizer/scripts/summarize.py "<URL_OR_BVID>" \
  --cli pi
```

*(If `uv` is unavailable, `.venv/bin/python skills/bili-summarizer/scripts/summarize.py ...` also works directly.)*

### Supported Arguments

- `source` (positional, required): Bilibili video URL (full URL, `b23.tv` short link, multi-part `?p=N` URL) or BV ID (e.g., `BV1xxxxxxxx`).
- `--cli`: AI CLI runner (`opencode` | `pi` | `agy`). Defaults to `pi`.
- `--model`: Optional model identifier passed through to the selected CLI. Omit to use the CLI's default model.
- `--output-dir`: Base output directory. Defaults to `$MEDIA_INSIGHT_DATA_DIR/notes` (`~/.local/share/media-insight/notes`). Each task creates `YYYYMMDD_<BV号>` (or `YYYYMMDD_<BV号>_p<N>` for multi-part videos where `p > 1`), which also serves as the CLI working directory (`cwd`).
- `--prompt`: Built-in prompt template name in `resources/prompts/` (default: `auto`), or a path to a custom `.md` prompt file.
- `--cookies-from-browser`: Browser to read Bilibili cookies from via `yt-dlp` (default: `edge`; supports profiles such as `"edge:Profile 1"`).
- `--cookies`: Optional path to a Netscape-format `cookies.txt` file (takes precedence over `--cookies-from-browser`; otherwise managed QR login cookies under `~/.local/share/media-insight/credentials/` are used automatically).
- `--reuse-transcript`: Skip `yt-dlp` download if `transcript.txt` and `metadata.json` already exist in the target task directory.
- `--ocr` / `--no-ocr` / `--no-asr`: Control dual-track local `mlx-whisper` ASR and macOS `Vision` OCR (enabled automatically in parallel whenever platform subtitles are absent).
- `--heartbeat-interval`: Seconds between liveness heartbeats while the CLI is quietly reasoning (default: `15`, `0` to disable).
- `--idle-timeout`: Max consecutive seconds with zero CLI events before terminating the process group (default: `180`, `0` to disable).
- `--timeout`: Total hard runtime cap in seconds for the summarization step (default: `600`, `0` to disable).
- `--quiet`: Reduce terminal progress output while still writing `state.json`, `events.jsonl`, and `run.log`.
- `--dry-run`: Fetch/clean subtitles and render `prompt.rendered.md`, then print the CLI command without executing it.

## Output Layout

Each run stores all artifacts in `<output-dir>/YYYYMMDD_<BV号>/`:

- `metadata.json`: Video title, author, duration, description, URL, BV ID, part number.
- `raw_sub.<lang>.<ext>`: Raw subtitle file downloaded by `yt-dlp`.
- `transcript.txt`: Cleaned transcript with sparse `[MM:SS]` timestamps.
- `prompt.rendered.md`: Final prompt rendered from the selected template and video metadata.
- `summary_<prompt>.md`: Final Markdown note with YAML Frontmatter prepended by the script.
- `state.json`: Persisted task state machine (`status`, `current_stage`, `pid`, `last_event_at`, `tokens`, `artifacts`, `error_code`).
- `events.jsonl`: Structured NDJSON event stream (stage transitions, reasoning/tool events, heartbeats) ready for CLI/SSE/bot consumers.
- `run.log`: Raw CLI stdout/stderr log streamed in real time for troubleshooting.

## Verification & Troubleshooting

1. Verify `summary_<prompt>.md` exists and is non-empty inside the reported task directory.
2. Report the generated summary file path and a brief preview of the result to the user.
3. If subtitle fetching fails due to missing captions, cookie expiry, or CLI flags, consult [references/cli-adapters.md](./references/cli-adapters.md).
4. Videos without platform subtitles automatically fall back to local Apple Silicon `mlx-whisper` ASR + macOS `Vision` OCR in parallel (configurable via `--no-ocr` / `--no-asr` and `MEDIA_INSIGHT_OCR_MAX_DURATION`).
