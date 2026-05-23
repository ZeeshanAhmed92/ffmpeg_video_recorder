# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this project is

A Flask web application ("FFDash") that schedules and manages FFmpeg recordings of live video streams (UDP multicast, RTSP, HTTP, YouTube). Recordings are stored as **hourly fragmented-MP4 archive files** plus a rolling **live HLS** folder for in-browser scrubback. The UI is a single-page app served from `templates/index.html`.

## Running the app

```bash
# Install Python dependencies
python3 -m pip install --user flask apscheduler psutil yt-dlp yt-dlp-ejs secretstorage

# Initialize the database (auto-runs on first start if DB missing)
python3 init_db.py

# Start the app (listens on 0.0.0.0:5004)
python3 app.py

# Production mode (uses daily-rotating log files instead of timestamped)
FLASK_ENV=production python3 app.py
```

System dependencies:
- `ffmpeg`, `ffprobe` on PATH.
- `node` ≥ v20 on PATH for YouTube n-challenge solving (without it, cookie-using YouTube clients fail with `No video formats found!`).
- For GPU encode/decode: NVIDIA drivers + `h264_nvenc` (used only for `/api/download_video`).

If UDP multicast streams don't connect, add the route:
```bash
sudo ip route add 224.0.0.0/4 dev <interface>   # e.g. enp3s0
```

YouTube cookies / Premium ad-free playback: see [YOUTUBE_COOKIES_SETUP.md](YOUTUBE_COOKIES_SETUP.md).

## Architecture

### Backend modules

| File | Role |
|------|------|
| `app.py` | Flask app, all API routes, APScheduler setup, `start_recording()` / `stop_recording()` |
| `ffmpeg_supervisor.py` | Daemon: monitors ffmpeg processes every **0.5 s**, restarts on crash with exponential backoff (**BASE=2 s → CAP=120 s**, max 8 retries). Also kills + restarts on **mtime-stall** (no new live `.ts` for 25 s = stream went silent). |
| `daily_jobs.py` | Cron at 5:00 AM and 10:30 PM: creates tomorrow's date folders, cleans `user_data/` sessions older than 1 hour, recycles oldest recording date folders when disk > 85%. |
| `transcoding_job.py` | Background MPEG-2 → H.264 transcoder (currently disabled in `app.py`). |
| `init_db.py` | Creates SQLite schema; auto-called on startup if DB missing. |

### Database (`app_database.db`)

- `input_sources` — stream name, URL, `record_folder_name` (alphanumeric slug), detected codec.
- `schedules` — per-source weekly schedule (JSON `schedule_slots`), status, PID.
- `settings` — key/value: `recording_folder` (default `/mnt/RECORD`), `chunk_duration` (s), `skip_duration` (s), `ytdlp_cookies_from_browser` (`firefox`/`chrome`/…), `ytdlp_cookies_file` (Netscape format path).

### Recording pipeline

Two ffmpeg outputs per source, written by one process from one input read:

1. **Hourly MP4 archive** — `<recording_folder>/<source>/<YYYYMMDD>/HHMM.mp4`.
   - `-segment_time 3600 -segment_atclocktime 1 -reset_timestamps 1`. Filename is strftime'd at file open, so a fresh ffmpeg started at 13:24:42 writes `1324.mp4` containing 13:24:42 → 14:00:00.
   - `-segment_format mp4 -segment_format_options movflags=+faststart`: each *closed* segment file has moov at the start with full sample tables. The currently-being-written segment is NOT a valid standalone MP4 (no moov yet) — `/api/recordings` substitutes the live HLS in for that slot's tail.
2. **Live HLS** — `<recording_folder>/<source>/live/seg_%05d.ts` + `live.m3u8`. 2-second segments, rolling 1-hour window (`-hls_list_size 1800 -hls_flags delete_segments`). Used both by the UI player for live scrubback and by the supervisor's mtime-stall watchdog as a liveness signal.

Lifecycle:
1. APScheduler cron fires `_cron_start_recording()` **`PREROLL_SEC` (30 s) before** the scheduled slot start. ffmpeg is warm by the slot's actual start, so the hour boundary cut is the first packet of that hour rather than (boundary + probe latency).
2. `start_recording()` registers `source_id` in `_starting_sources` under `recording_lock`, then `_start_recording_inner()` does the slow I/O (yt-dlp resolution, ffprobe, Popen). The guard prevents supervisor + gap-checker from racing into duplicate launches during the slow YouTube path.
3. For YouTube sources, ffmpeg's input is `pipe:0` — fed by a sidecar `yt-dlp -o -` process. yt-dlp handles all YouTube quirks (CDN URLs, n-challenge, Premium auth, DAI bypass). ffmpeg never talks to YouTube's HLS demuxer.
4. `active_recordings[source_id]` stores `process` (ffmpeg), `ytdlp_process` (yt-dlp sidecar, may be None), `started_at`, `source_url`, `output_dir`.
5. After slot start + 60 s, a cleanup cron deletes the pre-roll throwaway file (`<HHMM_30s_before_slot>.mp4`) — only for hour-aligned slot starts.

### YouTube path

For URLs whose host is in `_YOUTUBE_HOSTS`:
- yt-dlp launched as a subprocess with `--cookies-from-browser <browser>` (if configured), `--js-runtimes node`, `--extractor-args youtube:player_client=tv,mweb,web,android,ios`, format selector capped at `height<=720`.
- yt-dlp's stdout → ffmpeg stdin via `subprocess.PIPE`. Parent closes its handle to the pipe after Popen so ffmpeg gets EOF when yt-dlp dies.
- Both yt-dlp and ffmpeg stderr append to `Logs/ffmpeg_yt_<source>.log` (per-source diagnostic file).
- `stop_recording()` and the supervisor crash path both kill the yt-dlp sidecar via `_kill_proc()` before reaping ffmpeg.
- `resolve_youtube_url()` exists for inspection-only paths (tries `tv+cookies` → `mweb+cookies` → `ios` → `android` → `web+cookies` → `web`); the actual recording path uses the pipe.

### Supervisor watchdog logic (`ffmpeg_supervisor.py`)

For each entry in `active_recordings`, every 0.5 s:
- If `proc.poll() is None` (alive): check `_is_output_stalled(output_dir, info)` — looks at `live/seg_*.ts` mtimes **newer than `info['started_at']`** (so stale segments from prior runs don't false-positive). If the latest fresh segment is > `STALL_KILL_SEC` (25 s) old, send SIGKILL.
- If `proc.poll() is not None` (exited): reap the yt-dlp sidecar, then if exit code ∈ `{0, -15, 255}` treat as clean stop; otherwise `_record_crash()` + schedule delayed restart with `_should_be_recording_now()` re-check.
- `start_recording_fn` returns `True` if the source is recording (or another thread is starting it). `False` from a real failure (folder error, yt-dlp returned None, Popen errored without raising) triggers `_record_crash()` so backoff applies — without this, yt-dlp failures wouldn't increment the counter and the gap-checker would hammer every 5 s.

A separate **gap-checker** thread runs every 5 s and restarts any source whose `_should_be_recording_now()` is True but isn't in `active_recordings`. Both paths go through `start_recording()` and respect the `_starting_sources` guard.

### Schedule data shape

`schedules.schedule_slots` is a JSON dict `{ "mon": [{from: "HH:MM:SS", to: "HH:MM:SS"}, ...], ... }`. `re_schedule_recording()` and `schedule_recording()` convert this to merged week-second intervals, then create paired `start_<sid>_<idx>` / `stop_<sid>_<idx>` / `cleanup_<sid>_<idx>` cron jobs. All jobs use `misfire_grace_time=600 + coalesce=True` to survive minor APScheduler timing slip without missing the slot.

### VOD playback / download

- `GET /api/recording_slots` — one slot per clock-hour. Each `HHMM.mp4` file is mapped to a content-aware interval `(actual_start, eff_end)` where `actual_start = max(filename_start_sec, mtime − ffprobe_duration)` (ffprobe result cached in `<file>.meta.json` sidecar, invalidated by mtime change). This catches the "filename says 14:00 but ffmpeg started writing at 14:00:30" ghost-gap that the old filename-only logic missed.
- `GET /api/recordings?source=&date=&from=&to=` — returns one `source` descriptor per file whose `[wallStart, wallEnd]` (= same content-aware range as the slot) overlaps `[from, to]`. If the slot is live and the source's `live/live.m3u8` is live (mtime within 30 s), the LAST source is replaced by the live HLS — so the live-tail of the current hour plays via HLS, earlier closed archive files play as plain MP4.
- `GET /api/download_video` — trims edge segments, concats, transcodes to MP4 via `h264_nvenc` (GPU).
- `GET /recordings_rout/<path>` — serves both live playlists (from project CWD) and recorded files (from `recording_folder`).

### Frontend

Single HTML page (`templates/index.html`). Each section is loaded dynamically:
- `static/js/home.js` — system stats panel.
- `static/js/sources.js` — add/delete stream sources.
- `static/js/schedules.js` — weekly slot picker (noUiSlider, 15-min grid).
- `static/js/recordings.js` — browse and play recordings (Video.js). Custom **hour timeline** band UI:
  - **green** = recorded interval (clickable), **red** = gap or pre/post slot (not clickable), **yellow stripes** = live future.
  - `wall − wallStart` seeks; on `ended`, on `error`, or when `currentTime` reaches `wallEnd − 0.3 s`, auto-advances to the next source (so gaps and corrupt fragments don't freeze playback).
- `static/js/settings.js` — recording folder, durations, **YouTube cookies browser picker** with a `Test cookies` button that hits `POST /api/cookies/test` and shows a check/x diagnostic for cookies extracted, account-cookies recognized, Premium detected, JS runtime, n-challenge solved, resolved format.

### Logging

- Development (default): timestamped per-restart file under `Logs/`.
- Production (`FLASK_ENV=production`): daily-rotating `Logs/recorder_app.log`, 30-day retention.
- YouTube ffmpeg + yt-dlp stderr: per-source append-only `Logs/ffmpeg_yt_<source>.log` regardless of mode.
- Flask reloader child skips file logging (stdout only).

## Key conventions

- **All DB access** goes through `query_db()` / `execute_db()` / `db_connection()` in `app.py` — fresh connection per call with 15 s timeout.
- **`recording_lock`** must be held when reading/writing `active_recordings` or `_starting_sources`.
- **Filename format `HHMM.mp4`** in archive folders is load-bearing — `SEGMENT_RE = re.compile(r"^(\d{4})\.mp4$")`. Don't add seconds or session IDs without updating every parser in `/api/recording_slots`, `/api/recordings`, `_cron_cleanup_preroll`, etc.
- **`actual_start = mtime − ffprobe_duration`** is the canonical content-aware start time for an archive file. The filename's HHMM is just a stable bucket; the content actually starts somewhere in `[filename_start, eff_end]`. Always use the content-aware value in any seek / interval math.
- **GPU encode (`h264_nvenc`)** is only for `/api/download_video`. Live recording uses `-c copy` to avoid re-encoding latency — this is what makes the recorder cheap enough to run many concurrent sources on a single box.
- **Per-protocol input flags** via `get_input_flags_for_url()`:
  - HTTP/HTTPS → `-reconnect 1 -reconnect_streamed 1 -reconnect_at_eof 1 -reconnect_delay_max 1 -rw_timeout 15s`.
  - RTSP → `-rtsp_transport tcp -stimeout 15s`.
  - UDP → no I/O timeout (silence ≠ death; the mtime-stall watchdog decides when to restart).
  - YouTube (pipe:0) → no protocol flags; yt-dlp handles networking.
