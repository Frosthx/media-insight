# CLI Adapters & Troubleshooting Reference

## 1. Prerequisites

- **Python & uv**: Python 3.13+ and `uv` (recommended via `mise use -g python@3.13 uv`). `scripts/summarize.py` includes PEP 723 inline script metadata so `uv run` automatically picks Python 3.13+ and manages any future third-party dependencies.
- **yt-dlp**: Must be installed and available on `PATH` (e.g., `brew install yt-dlp`).
- **AI CLI**: At least one of `opencode`, `pi`, or `agy` installed and authenticated.

## 2. CLI Runner Command Mapping

All runners execute with `cwd` set to the per-task directory (`<output-dir>/YYYYMMDD_<BV号>`), where `metadata.json`, `transcript.txt`, and `prompt.rendered.md` already exist.

| `--cli` | Invoked Command | Model Flag (when `--model` is passed) |
| :------ | :-------------- | :------------------------------------ |
| `pi` (default) | `pi --mode json --no-session <instruction>` | `--model <model>` |
| `opencode` | `opencode run --standalone --format json --thinking --auto --archived <instruction>` | `--model <model>` |
| `agy` | `agy --print <instruction> --output-format stream-json --mode accept-edits --disable-slash-commands` | `--model <model>` |

- All runners run in an isolated process group (`start_new_session=True`, `stdin=DEVNULL`), stream raw output to `run.log`, normalize CLI JSON events into `events.jsonl`, and emit periodic heartbeats (`--heartbeat-interval`, default 15s) during quiet thinking or large file writes.
- Default timeouts: `--idle-timeout 180` (complete silence) and `--timeout 600` (hard cap); pass `0` to disable either.
- `--model` is passed through verbatim without hardcoded allowlists.
- Use `--extra-cli-arg` (repeatable) if your local CLI version requires additional flags.
- If a CLI finishes cleanly without writing the target file, the runner falls back to the structured assistant text extracted from its JSON event stream.

## 3. Bilibili Cookie Notes (macOS + Edge)

- Default behavior passes `--cookies-from-browser edge` to `yt-dlp`.
- First run on macOS may trigger a Keychain prompt for `Microsoft Edge Safe Storage`; choose **Always Allow** for unattended runs.
- Multi-profile Edge setups can specify a profile, e.g. `--cookies-from-browser "edge:Profile 1"`.
- To avoid Keychain prompts completely, export Bilibili cookies to a Netscape `cookies.txt` file and pass `--cookies /path/to/cookies.txt`.
- If Bilibili returns empty subtitles even though the video shows captions in the browser, your Edge Bilibili session (`SESSDATA`) has likely expired — reopen bilibili.com in Edge and log in again.

## 4. Extending the No-Subtitle ASR Hook

When a video has no native or AI subtitles, `scripts/summarize.py` calls `UnimplementedASRProvider.transcribe()` in `scripts/lib/asr.py`.

To implement local speech-to-text later (e.g., `mlx-whisper` or `faster-whisper`):
1. Add the package to the PEP 723 `dependencies = [...]` block at the top of `scripts/summarize.py` (automatically resolved by `uv run`).
2. Implement a subclass of `BaseASRProvider` in `scripts/lib/asr.py` that downloads audio via `yt-dlp` and produces a standard `.srt` file.
3. Wire it into `get_asr_provider()` in `scripts/lib/asr.py`.
4. The downstream `cleaner.py` → `runners.py` → `writer.py` pipeline will automatically reuse the generated SRT with zero changes.
