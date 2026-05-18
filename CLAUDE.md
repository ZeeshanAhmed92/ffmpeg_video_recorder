# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this project is

A Flask web application ("FFDash") that schedules and manages FFmpeg recordings of live video streams (UDP multicast, RTSP, HTTP). Recordings are stored as HLS `.ts` segments. The UI is a single-page app served from `templates/index.html`.

## Running the app

```bash
# Install Python dependencies
python3 -m pip install --user flask apscheduler psutil

# Initialize the database (auto-runs on first start if DB missing)
python3 init_db.py

# Start the app (listens on 0.0.0.0:5000)
python3 app.py

# Production mode (uses daily-rotating log files instead of timestamped)
FLASK_ENV=production python3 app.py
```

System dependencies: `ffmpeg`, `ffprobe` (must be on PATH). For GPU encode/decode, NVIDIA drivers and `h264_nvenc` support are required.

If UDP multicast streams don't connect, add the route:
```bash
sudo ip route add 224.0.0.0/4 dev <interface>   # e.g. enp3s0
```

## Architecture

### Backend modules

| File | Role |
|------|------|
| `app.py` | Flask app, all API routes, APScheduler setup, recording start/stop logic |
| `ffmpeg_supervisor.py` | Daemon thread: monitors FFmpeg processes every 2 s, restarts on crash with exponential backoff (10 s → 10 min cap, max 8 retries) |
| `daily_jobs.py` | Scheduled at 5:00 AM and 10:30 PM: creates tomorrow's date folders, cleans `user_data/` sessions older than 1 hour, recycles oldest recording folders when disk > 85% |
| `transcoding_job.py` | Background MPEG-2 → H.264 transcoder (currently disabled in `app.py`) |
| `init_db.py` | Creates SQLite schema; run standalone or called automatically on startup |

### Database (`app_database.db`)

Three tables:
- `input_sources` — stream name, URL, `record_folder_name` (alphanumeric slug), detected codec
- `schedules` — per-source weekly schedule (JSON `schedule_slots`), status, PID
- `settings` — key/value: `recording_folder` (default `RECORD`), `chunk_duration` (seconds), `skip_duration`

### Recording pipeline

1. APScheduler fires `start_recording()` at the scheduled cron time.
2. FFmpeg is launched as a subprocess in `<recording_folder>/<source_folder>/` with HLS output:
   - Segments: `<YYYY-MM-DD>/<source_id>_<chunk_dur>_<HH-MM-SS>.ts`
   - Playlist: `<source_id>_playlist.m3u8`
3. `active_recordings[source_id]` stores the `Popen` handle + metadata.
4. `ffmpeg_supervisor` daemon watches all active processes; on unexpected exit it schedules a delayed restart (backoff) and re-checks the schedule slot before actually restarting.
5. A gap-checker thread runs every 60 s and restarts any source that should be recording but isn't.

### VOD playback / download

- `GET /api/recordings` generates a per-user VOD M3U8 playlist into `user_data/<session_id>/` by scanning `.ts` files in the requested date folder and filtering by time range.
- `GET /api/download_video` trims edge segments, writes a concat list, and transcodes to MP4 using `h264_nvenc` (GPU).
- `GET /recordings_rout/<path>` serves both live playlists (from project CWD) and recorded `.ts` files (from the recording folder).

### Frontend

Single HTML page (`templates/index.html`). Each section is loaded dynamically via JS:
- `static/js/home.js` — system stats panel
- `static/js/sources.js` — add/delete stream sources
- `static/js/schedules.js` — weekly slot picker (noUiSlider)
- `static/js/recordings.js` — browse and play recordings (Video.js)
- `static/js/settings.js` — recording folder, chunk duration, skip duration

### Logging

Development: a new timestamped log file under `Logs/` is created on each restart.  
Production (`FLASK_ENV=production`): daily-rotating `Logs/recorder_app.log` kept for 30 days.  
The Flask reloader child process skips file logging (only stdout).

## Key conventions

- All DB access goes through `query_db()` / `execute_db()` / `db_connection()` context manager in `app.py` — these open a fresh connection per call with a 15 s timeout.
- `recording_lock` (threading.Lock) must be held when reading or writing `active_recordings`.
- TS segment filename format is load-bearing: `{session_id}_{duration}_{HH-MM-SS}.ts`. Many parsing functions rely on this pattern — don't change it without updating all parsers.
- GPU encode (`h264_nvenc`) is used for downloads; CPU copy is used for live recording to avoid re-encoding latency.
