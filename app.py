from flask import Flask, render_template, request, jsonify, send_from_directory, Response
import sqlite3
import threading
import time
import subprocess
import os
import json
import logging
import re
from datetime import datetime, timedelta
from pathlib import Path
import math
import glob
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.jobstores.base import JobLookupError
from collections import defaultdict
from daily_jobs import setup_daily_jobs
from transcoding_job import setup_transcoding_job
from logging.handlers import TimedRotatingFileHandler
from init_db import init_db
import psutil
import shutil
import signal
from contextlib import contextmanager
import sqlite3
from concurrent.futures import ThreadPoolExecutor, as_completed
from ffmpeg_supervisor import ffmpeg_supervisor, start_gap_checker, _mark_started, _clear_restart_state

scheduler = BackgroundScheduler(timezone="Asia/Kolkata")
scheduler.start()




app = Flask(__name__)
DB = "app_database.db"

active_recordings = {}
recording_schedules = {}

# Cached psutil.Process objects keyed by PID — reused across /api/process_stats
# calls so cpu_percent(interval=None) has a prior sample and returns real data.
_psutil_proc_cache: dict = {}

# ── PID tracking ─────────────────────────────────────────────────────────────
# Persist ffmpeg PIDs across app restarts so orphaned processes are killed
# when the app starts up again. File lives next to app.py.
_PIDS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "active_ffmpeg_pids.json")
_pids_file_lock = threading.Lock()

def _save_pid(source_id, pid):
    with _pids_file_lock:
        try:
            pids = {}
            if os.path.exists(_PIDS_FILE):
                with open(_PIDS_FILE) as f:
                    pids = json.load(f)
            pids[str(source_id)] = pid
            with open(_PIDS_FILE, "w") as f:
                json.dump(pids, f)
        except Exception:
            pass

def _remove_pid(source_id):
    with _pids_file_lock:
        try:
            if not os.path.exists(_PIDS_FILE):
                return
            with open(_PIDS_FILE) as f:
                pids = json.load(f)
            pids.pop(str(source_id), None)
            with open(_PIDS_FILE, "w") as f:
                json.dump(pids, f)
        except Exception:
            pass

def _kill_orphaned_processes():
    """On startup: kill any ffmpeg PIDs saved from the previous app run."""
    if not os.path.exists(_PIDS_FILE):
        return
    try:
        with open(_PIDS_FILE) as f:
            pids = json.load(f)
        for source_id, pid in pids.items():
            try:
                os.kill(pid, signal.SIGTERM)
                logger.info("[STARTUP] Sent SIGTERM to orphaned ffmpeg PID %s (source %s)", pid, source_id)
            except ProcessLookupError:
                pass  # already dead
            except Exception as e:
                logger.warning("[STARTUP] Could not signal PID %s: %s", pid, e)
        os.remove(_PIDS_FILE)
        logger.info("[STARTUP] Orphan PID cleanup done (%d entries)", len(pids))
    except Exception as e:
        logger.warning("[STARTUP] PID file cleanup failed: %s", e)

# Sources whose start_recording() is mid-flight (between the recording_lock
# release and Popen completing). YouTube resolution + ffprobe can take 5-10 s;
# without this guard, the supervisor's restart thread and the gap-checker
# race each other into the same source, both wait on yt-dlp, then both spawn
# ffmpeg ~1 s apart — one immediately terminates the other via the
# duplicate-URL path, creating a churn loop. Checked + populated under
# recording_lock so the check is atomic.
_starting_sources = set()

recording_lock = threading.Lock()

# Paths that failed faststart conversion this session — skipped on retries to
# avoid log spam. Cleared on app restart so corrupt files get one fresh attempt.
_faststart_skip: set = set()

# Per-session live-HLS tail processes (tail+ffmpeg pairs). Killed when the
# same session requests a new live slot, so we don't accumulate stragglers.
_live_hls_processes = {}
_live_hls_lock = threading.Lock()

# Per-session, per-source live H.264 transcoders: MPEG-2 sources need on-the-fly
# transcoding to be playable in browsers (MSE / hls.js can't decode mpeg2video).
# Keyed by (session_id, source_folder_name) → {"proc", "m3u8", "out_dir", "last_seen"}.
# Idempotent on /api/recordings polls: existing live process is reused while
# alive, and the reaper kills it ~60 s after the last poll (tab closed).
_live_h264_sessions = {}
_live_h264_lock = threading.Lock()
LIVE_H264_IDLE_KILL_SEC = 90

# Cached NVENC availability — probed once via nvidia-smi. Used by the live
# transcoder to pick h264_nvenc vs libx264.
_nvenc_available_cache = None


def _nvenc_available() -> bool:
    global _nvenc_available_cache
    if _nvenc_available_cache is None:
        try:
            subprocess.check_output(
                ['nvidia-smi', '--query-gpu=name', '--format=csv,noheader'],
                stderr=subprocess.DEVNULL, timeout=3,
            )
            _nvenc_available_cache = True
        except Exception:
            _nvenc_available_cache = False
    return _nvenc_available_cache

# A file is considered "live" if its mtime was updated this recently.
LIVE_FILE_MTIME_THRESHOLD_SEC = 30


# Recorded segment filename convention:
#   * HH00.mp4         — currently-being-written "head" file for hour HH.
#                        New recordings ALWAYS use the HH00 (hour-bucketed)
#                        name; the minute slot is always 00 because the file
#                        opens at clock-hour rotation.
#   * HH00_p<N>.mp4    — earlier part of hour HH, renamed out of the way when
#                        a fresh run reopened the same hour (e.g. after a
#                        crash mid-hour). N starts at 1 and increments.
#   * HHMM.mp4 (legacy) — older recordings created before the hour-bucketed
#                         naming change. The regex still matches them so the
#                         player can browse historical data.
# group(1) is the HHMM prefix (always HH00 for new files), group(2) is the
# optional part number ("1", "2", ...) or None for the live head.
SEGMENT_EXT = ".mp4"
SEGMENT_RE = re.compile(r"^(\d{4})(?:_p(\d+))?\.mp4$")
SEGMENT_TIME_FMT = "%H%M"


# Thread-local storage for database connections
thread_local = threading.local()


# ------------------- Logging Setup -------------------
log_dir = "Logs"
os.makedirs(log_dir, exist_ok=True)

# Detect environment
is_dev_mode = os.environ.get("FLASK_ENV") != "production"
is_flask_reloader = os.environ.get("WERKZEUG_RUN_MAIN") != "true"

# Skip file logging for Flask reloader process in development
if is_dev_mode and is_flask_reloader:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        handlers=[logging.StreamHandler()],
        force=True
    )
    logger = logging.getLogger(__name__)
    logger.info("👀 Flask reloader process (no file logging)")
else:
    # Setup file logging (both dev main process and production)
    handlers = [logging.StreamHandler()]
    
    if is_dev_mode:
        # Development: Timestamped files (one per restart)
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        log_file = os.path.join(log_dir, f"{timestamp}.log")
        file_handler = logging.FileHandler(log_file, mode="a", encoding="utf-8")
        log_msg = f"✅ Development logging → {log_file}"
    else:
        # Production: Daily rotating logs
        log_file = os.path.join(log_dir, "recorder_app.log")
        file_handler = TimedRotatingFileHandler(
            log_file,
            when="midnight",
            interval=1,
            backupCount=30,
            encoding="utf-8"
        )
        file_handler.suffix = "%Y-%m-%d"
        log_msg = f"✅ Production logging → {log_file} (daily rotation)"
    
    file_handler.setLevel(logging.INFO)
    file_handler.setFormatter(logging.Formatter(
        "%(asctime)s [%(levelname)s] [%(name)s] %(message)s"
    ))
    handlers.append(file_handler)
    
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] [%(name)s] %(message)s",
        handlers=handlers,
        force=True
    )
    
    logger = logging.getLogger(__name__)
    logger.info(log_msg)



# ------------------- DB Utility -------------------
@contextmanager
def db_connection():
    conn = sqlite3.connect(DB, timeout=15)  # ← important!
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def query_db(query, args=(), one=False):
    with db_connection() as conn:
        cur = conn.execute(query, args)
        rows = [dict(row) for row in cur.fetchall()]
        return (rows[0] if rows else None) if one else rows


def execute_db(query, args=()):
    with db_connection() as conn:
        conn.execute(query, args)

def execute_and_return_cursor(query, args=()):
    with db_connection() as conn:
        cur = conn.execute(query, args)
        return cur  # return cursor so caller can get .lastrowid or .rowcount
    
# ------------------- Settings page -------------------
def get_setting(key, default=None):
    row = query_db("SELECT value FROM settings WHERE key = ?", (key,), one=True)
    return row["value"] if row else default

def set_setting(key, value):
    execute_db("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (key, value))


def _to_folder_date(date_str):
    # FFmpeg writes segments under YYYYMMDD folders; the frontend's <input type="date">
    # uses YYYY-MM-DD. Translate at the API boundary so the on-disk layout doesn't
    # need a migration.
    if date_str and len(date_str) == 10 and date_str[4] == "-" and date_str[7] == "-":
        return date_str.replace("-", "")
    return date_str


def _from_folder_date(folder_name):
    if folder_name and len(folder_name) == 8 and folder_name.isdigit():
        return f"{folder_name[:4]}-{folder_name[4:6]}-{folder_name[6:]}"
    return folder_name


def update_recording_status_on_schedule_db(source_id, status, msg="", pid=0):
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    
    execute_db(
        """UPDATE schedules
           SET status     = ?,
               status_msg = ?,
               pid        = ?,
               update_time = ?
           WHERE source_id = ?""",
        (status, msg, pid, now_str, source_id)
    )

# ------------------- Scheduler Logic -------------------
def _kill_proc(proc, label, timeout=10):
    """terminate→wait→kill helper. No-op if proc is None or already exited."""
    if proc is None:
        return
    if proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        logger.warning(f"[STOP] {label} did not exit in {timeout}s, killing")
        try:
            proc.kill()
        except Exception:
            pass
    except Exception as e:
        logger.warning(f"[STOP] terminating {label} raised: {e}")


def stop_recording(schedule_data):
    source_id = schedule_data["source_id"]

    with recording_lock:
        info = active_recordings.get(source_id)

        if not info:
            logger.info(f" Recording {source_id} already stopped or not found.")
            return

        process = info["process"]
        yt_proc = info.get("ytdlp_process")

        if process.poll() is None:
            logger.info(f"Stopping recording for {source_id} at {datetime.now()}")
            try:
                process.terminate()
                process.wait(timeout=10)
                update_recording_status_on_schedule_db(source_id, "completed", "Recording stopped successfully")
            except subprocess.TimeoutExpired:
                process.kill()
                update_recording_status_on_schedule_db(source_id, "stop_failed", "Recording force-killed (timeout)")
            logger.info(f" Recording {source_id} stopped successfully.")
        else:
            update_recording_status_on_schedule_db(source_id, "completed", "Recording finished")
            logger.info(f" Recording {source_id} already exited.")

        # Kill the yt-dlp sidecar (if any) after ffmpeg. Order matters: ffmpeg
        # closing its stdin causes yt-dlp to fail writing and exit, but we
        # explicitly terminate to be sure no orphan yt-dlp keeps the pipe open.
        _kill_proc(yt_proc, f"yt-dlp[{source_id}]", timeout=5)

        active_recordings.pop(source_id, None)
        _remove_pid(source_id)


# ------------------- YouTube URL helpers -------------------
_YOUTUBE_HOSTS = {
    "youtube.com", "www.youtube.com", "m.youtube.com",
    "music.youtube.com", "youtu.be",
}

def is_youtube_url(url):
    try:
        from urllib.parse import urlparse
        host = (urlparse(url).hostname or "").lower()
        return host in _YOUTUBE_HOSTS
    except Exception:
        return False


# Channel-shape URLs: handle (@name), channel/UCxxx, c/Name, user/Name —
# optionally suffixed with /live or /streams. These don't point at a fixed
# video ID, so the live broadcast they refer to can rotate; we must re-resolve
# them to a concrete watch URL on every yt-dlp spawn.
_YT_CHANNEL_PATH_RE = re.compile(
    r"^/(?:@[^/]+|channel/UC[^/]+|c/[^/]+|user/[^/]+)(?:/.*)?$"
)

def is_youtube_channel_url(url):
    try:
        from urllib.parse import urlparse
        parsed = urlparse(url)
        if (parsed.hostname or "").lower() not in _YOUTUBE_HOSTS:
            return False
        return bool(_YT_CHANNEL_PATH_RE.match(parsed.path or ""))
    except Exception:
        return False


def get_ytdlp_cookie_opts():
    browser = (get_setting("ytdlp_cookies_from_browser") or "").strip()
    cookiefile = (get_setting("ytdlp_cookies_file") or "").strip()
    if browser:
        return {"cookiesfrombrowser": (browser, None, None, None)}
    if cookiefile:
        return {"cookiefile": cookiefile}
    return {}


def resolve_youtube_url(watch_url):
    """Resolve a YouTube watch URL to a direct CDN HLS playlist URL via yt-dlp.

    Returns a dict {"url": <cdn_url>, "http_headers": {...}} or None on failure.
    The http_headers dict is critical: YouTube's CDN refuses requests for
    ios/android-client-derived URLs unless the matching User-Agent / Origin /
    PO Token headers are present. Without them ffmpeg gets 403s, retries
    silently via -reconnect, and never writes a byte — the watchdog then kills
    it for "output stalled" within 25 s.

    Tries multiple yt-dlp player_client backends in order. The default 'web'
    client requires a PO Token / n-sig that yt-dlp can't compute without a JS
    runtime; 'tv' and 'mweb' accept cookies AND skip PO Token; 'ios' and
    'android' are anonymous-only but usually work for public live streams."""
    try:
        import yt_dlp
    except ImportError:
        logger.error("yt-dlp is not installed — cannot resolve YouTube URL")
        return None

    # Cap at 720p HLS. Lower bitrate ≈ fewer dropped packets on flaky CDN
    # paths and faster reconnect-resume on the variant playlist. Fall back
    # progressively if 720p HLS isn't offered for this stream.
    fmt = ("best[protocol^=m3u8][height<=720]"
           "/best[height<=720]"
           "/best[protocol^=m3u8]"
           "/best")
    cookie_opts = get_ytdlp_cookie_opts()
    base_opts = {"format": fmt, "quiet": True, "no_warnings": True,
                 "skip_download": True, "noplaylist": True}

    def _extract(opts):
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(watch_url, download=False)
        if info.get("requested_formats"):
            with yt_dlp.YoutubeDL(dict(opts, format=fmt)) as ydl2:
                info = ydl2.extract_info(watch_url, download=False)
        return info

    # Attempt order: cookies-using clients FIRST so logged-in identity actually
    # gets applied. The default 'web' client requires a PO Token / n-sig that
    # yt-dlp can't compute without a JS runtime — that's why plain web+cookies
    # silently fails with "No video formats found!". The 'tv' and 'mweb'
    # clients accept cookies AND don't need PO Token, so they're the correct
    # cookie path.
    #
    #   1. tv + cookies — TV interface client; primary cookie path. Required
    #      for members-only / Premium-quality / age-gated streams.
    #   2. mweb + cookies — mobile-web fallback; same cookies, different API.
    #   3. ios — no cookies; bypasses PO Token entirely. Good anonymous path.
    #   4. android — no cookies; secondary anonymous path.
    #   5. web + cookies — legacy attempt for older yt-dlp versions where 'tv'
    #      isn't recognized. Will only succeed if PO Token isn't required.
    #   6. web — no cookies; last resort.
    def _with_client(opts, client):
        merged = dict(opts)
        merged["extractor_args"] = {"youtube": {"player_client": [client]}}
        return merged

    attempts = []
    if cookie_opts:
        attempts.append(("tv+cookies",   _with_client({**base_opts, **cookie_opts}, "tv")))
        attempts.append(("mweb+cookies", _with_client({**base_opts, **cookie_opts}, "mweb")))
    attempts.extend([
        ("ios",     _with_client(base_opts, "ios")),
        ("android", _with_client(base_opts, "android")),
    ])
    if cookie_opts:
        attempts.append(("web+cookies", {**base_opts, **cookie_opts}))
    attempts.append(("web", dict(base_opts)))

    last_err = None
    for label, opts in attempts:
        try:
            info = _extract(opts)
            url = info.get("url")
            if url:
                logger.info(f"yt-dlp resolved {watch_url} via '{label}' client")
                return {
                    "url": url,
                    "http_headers": info.get("http_headers", {}) or {},
                }
        except Exception as e:
            last_err = e
            logger.warning(f"yt-dlp '{label}' client failed: {e}")

    logger.error(f"yt-dlp exhausted all clients for {watch_url}: {last_err}")
    return None


def resolve_channel_to_live_watch_url(channel_url):
    """Resolve a YouTube channel URL (@handle, /channel/UCxxx, /c/Name, /user/Name)
    to the current live broadcast's watch?v=<id> URL.

    Strategy: try <base>/live first (cheap, works for most channels), then fall
    back to <base>/streams with extract_flat=True and pick the first entry whose
    live_status indicates it's currently live. Returns None if no live broadcast
    can be found — the supervisor's crash-backoff handles repeated failures.
    """
    try:
        import yt_dlp
    except ImportError:
        logger.error("yt-dlp is not installed — cannot resolve channel URL")
        return None

    from urllib.parse import urlparse, urlunparse

    parsed = urlparse(channel_url)
    path = (parsed.path or "").rstrip("/")
    for suffix in ("/live", "/streams", "/featured", "/videos"):
        if path.endswith(suffix):
            path = path[: -len(suffix)]
            break
    base = urlunparse((parsed.scheme or "https", parsed.netloc, path, "", "", ""))

    cookie_opts = get_ytdlp_cookie_opts()

    # Attempt A: <base>/live — yt-dlp follows the redirect to the active
    # broadcast video for channels that expose it.
    live_url = base + "/live"
    try:
        opts = {
            "quiet": True, "no_warnings": True, "skip_download": True,
            "noplaylist": True, **cookie_opts,
        }
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(live_url, download=False) or {}
        vid_id = info.get("id")
        live_status = info.get("live_status")
        is_live = info.get("is_live") or live_status == "is_live"
        if vid_id and is_live:
            return f"https://www.youtube.com/watch?v={vid_id}"
        if vid_id and live_status in ("is_upcoming", "post_live"):
            logger.info(f"Channel {channel_url}: /live is {live_status}, not started")
    except Exception as e:
        logger.info(f"Channel {channel_url}: /live probe failed ({e}); trying /streams")

    # Attempt B: <base>/streams with extract_flat — enumerate the streams tab
    # and pick the first entry that's actually live.
    streams_url = base + "/streams"
    try:
        opts = {
            "quiet": True, "no_warnings": True, "skip_download": True,
            "extract_flat": True, **cookie_opts,
        }
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(streams_url, download=False) or {}
        entries = info.get("entries") or []
        for entry in entries:
            if not entry:
                continue
            live_status = entry.get("live_status")
            if live_status == "is_live" or entry.get("is_live"):
                vid_id = entry.get("id")
                if vid_id:
                    return f"https://www.youtube.com/watch?v={vid_id}"
    except Exception as e:
        logger.info(f"Channel {channel_url}: /streams probe failed ({e}); trying /featured")

    # Attempt C: <base>/featured — channels like AajTakHD don't expose /live
    # or /streams, but pin their live broadcast inside a playlist on the home
    # tab. Walk the featured tab's playlist entries and peek the first few
    # items of each playlist for a live video.
    featured_url = base + "/featured"
    try:
        opts = {
            "quiet": True, "no_warnings": True, "skip_download": True,
            "extract_flat": True, **cookie_opts,
        }
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(featured_url, download=False) or {}
        for entry in (info.get("entries") or []):
            if not entry:
                continue
            entry_url = entry.get("url") or ""
            if "/playlist?list=" not in entry_url:
                continue
            try:
                pl_opts = {
                    "quiet": True, "no_warnings": True, "skip_download": True,
                    "extract_flat": True, "playlist_items": "1:5", **cookie_opts,
                }
                with yt_dlp.YoutubeDL(pl_opts) as ydl2:
                    pl_info = ydl2.extract_info(entry_url, download=False) or {}
                for item in (pl_info.get("entries") or []):
                    if not item:
                        continue
                    if item.get("live_status") == "is_live" or item.get("is_live"):
                        vid_id = item.get("id")
                        if vid_id:
                            return f"https://www.youtube.com/watch?v={vid_id}"
            except Exception as e:
                logger.debug(f"Channel {channel_url}: playlist {entry_url} probe failed: {e}")
                continue
    except Exception as e:
        logger.warning(f"Channel {channel_url}: /featured probe failed: {e}")

    return None


def detect_stream_codec(source_url):
    """Detect video codec of a live stream using ffprobe"""
    try:
        result = subprocess.check_output([
            'ffprobe', '-v', 'error',
            '-timeout', '15000000',
            '-select_streams', 'v:0',
            '-show_entries', 'stream=codec_name',
            '-of', 'default=noprint_wrappers=1:nokey=1',
            source_url
        ], timeout=15, stderr=subprocess.DEVNULL).decode().strip().lower()
        logger.info(f"Detected stream codec: {result} for {source_url}")
        return result
    except Exception as e:
        logger.warning(f"ffprobe codec detection failed for {source_url}: {e}")
        return None


def detect_audio_codec(source_url, timeout_sec=8):
    """Detect audio codec of a live stream using ffprobe.

    Returns codec name (e.g. 'mp3', 'aac', 'ac3') when the audio stream has
    valid parameters (non-zero sample_rate and channels), or None when:
      - no audio stream is found
      - the audio stream exists but has sample_rate=0 or channels=0 (broken
        MPEG-TS PMT entry with no usable codec parameters — attempting AAC
        transcoding would crash ffmpeg's filter graph with time_base=1/0)
    """
    try:
        raw = subprocess.check_output([
            'ffprobe', '-v', 'error',
            '-timeout', f'{int(timeout_sec * 1_000_000)}',
            '-analyzeduration', f'{int(timeout_sec * 1_000_000)}',
            '-probesize', '5000000',
            '-select_streams', 'a:0',
            '-show_entries', 'stream=codec_name,sample_rate,channels',
            '-of', 'default=noprint_wrappers=1',
            source_url
        ], timeout=timeout_sec + 2, stderr=subprocess.DEVNULL).decode().strip()

        params: dict[str, str] = {}
        for line in raw.splitlines():
            if '=' in line:
                k, v = line.split('=', 1)
                params[k.strip()] = v.strip()

        codec = params.get('codec_name', '').strip().lower()
        sample_rate = int(params.get('sample_rate', '0') or '0')
        channels = int(params.get('channels', '0') or '0')

        if not codec:
            logger.info(f"No audio stream detected for {source_url}")
            return None

        if sample_rate == 0 or channels == 0:
            logger.warning(
                f"Audio codec '{codec}' detected for {source_url} "
                f"but sample_rate={sample_rate}, channels={channels} — "
                f"broken PMT entry, recording without audio"
            )
            return None

        logger.info(f"Detected audio: codec={codec} sample_rate={sample_rate} channels={channels} for {source_url}")
        return codec
    except Exception as e:
        logger.warning(f"ffprobe audio codec detection failed for {source_url}: {e}")
        return None

def _detect_audio_from_segments(live_folder, source_folder=None):
    """Probe audio codec from local files when the live UDP probe fails.

    Tries in order:
      1. Most-recent HLS .ts segment (fast, but may have no audio if previous
         run also recorded video-only).
      2. Recent closed hourly MP4 archive files (reliable — they were written
         by an earlier run that may have had correct audio detection).

    Used as a fallback when detect_audio_codec() fails on the live UDP
    multicast URL (e.g. no multicast route / no IGMP membership at probe time).
    Returns codec name or None.
    """
    import glob as _glob

    def _probe_file(path):
        try:
            raw = subprocess.check_output([
                'ffprobe', '-v', 'error',
                '-select_streams', 'a:0',
                '-show_entries', 'stream=codec_name,sample_rate,channels',
                '-of', 'default=noprint_wrappers=1',
                path
            ], timeout=5, stderr=subprocess.DEVNULL).decode().strip()
            params = {}
            for line in raw.splitlines():
                if '=' in line:
                    k, v = line.split('=', 1)
                    params[k.strip()] = v.strip()
            codec = params.get('codec_name', '').strip().lower()
            sample_rate = int(params.get('sample_rate', '0') or '0')
            channels = int(params.get('channels', '0') or '0')
            if codec and sample_rate > 0 and channels > 0:
                return codec
        except Exception:
            pass
        return None

    # 1. Most-recent live TS segment.
    ts_files = sorted(_glob.glob(os.path.join(live_folder, 'seg_*.ts')))
    if ts_files:
        result = _probe_file(ts_files[-1])
        if result:
            return result

    # 2. Recent closed hourly MP4 archives (exclude _p files — they may have
    #    no moov yet, and they might have been created during a broken run).
    if source_folder:
        mp4_files = sorted(
            f for f in _glob.glob(os.path.join(source_folder, '*', '*.mp4'))
            if SEGMENT_RE.match(os.path.basename(f))  # only HHMM.mp4, not _p
        )
        for mp4 in reversed(mp4_files[-5:]):
            result = _probe_file(mp4)
            if result:
                return result

    return None


def get_aspect_ratio_bsf(codec):
    """Return aspect ratio flags: BSF for stream metadata + -aspect for container DAR."""
    if codec == 'h264':
        return ["-bsf:v", "h264_metadata=sample_aspect_ratio=16/9", "-aspect", "16:9"]
    elif codec == 'mpeg2video':
        return ["-bsf:v", "mpeg2_metadata=display_aspect_ratio=16/9", "-aspect", "16:9"]
    else:
        return ["-aspect", "16:9"]


def get_input_flags_for_url(url):
    """Per-protocol input flags. Goal: keep one ffmpeg alive across transient
    drops so the -segment_atclocktime cut at the next clock-hour stays clean
    and we don't pay restart latency at boundaries.

    HTTP/HLS/YouTube → -reconnect family lets ffmpeg survive TCP/HLS resets
    in-process. -rw_timeout bounds a hung read.
    UDP → no I/O timeout: connectionless, so a silent gap is the *expected*
    state; killing on first silence is exactly the wrong move. The supervisor's
    mtime-stall watchdog decides when ffmpeg is actually dead.
    RTSP → TCP transport + -stimeout makes drops detectable through the socket.

    Probe time is kept small (2s / 1MB) because the codec is cached in the DB
    and detect_stream_codec() already ran once."""
    from urllib.parse import urlparse
    scheme = (urlparse(url).scheme or "").lower()

    common = [
        "-fflags", "+discardcorrupt+genpts",
        "-analyzeduration", "1000000",
        "-probesize", "1000000",
    ]

    if scheme in ("http", "https"):
        return [
            "-reconnect", "1",
            "-reconnect_streamed", "1",
            "-reconnect_at_eof", "1",
            # 1 s cap → ffmpeg retries every second instead of doing exponential
            # backoff up to 5 s. Source-side drops on YouTube CDN are typically
            # sub-second; we'd rather hammer the retry than lose more content.
            "-reconnect_delay_max", "1",
            "-rw_timeout", "15000000",
            *common,
        ]
    if scheme in ("rtsp", "rtsps"):
        return [
            "-rtsp_transport", "tcp",
            "-stimeout", "15000000",
            *common,
        ]
    if scheme == "udp":
        # No -timeout: UDP silence ≠ dead source.
        return [
            "-fflags", "+discardcorrupt+genpts",
            "-analyzeduration", "1000000",
            "-probesize", "1000000",
        ]
    # Unknown protocol → preserve old behavior (bounded I/O timeout).
    return ["-timeout", "15000000", *common]


def start_recording(schedule_data, multiDay, cached_codec=None):
    """Outer wrapper: dedup + concurrency guard around the slow start body.

    Returns True if the source is (or is being concurrently) recording by the
    time we return, False if a real failure occurred (folder error, yt-dlp,
    etc.). The supervisor and gap-checker use this signal to decide whether
    to apply backoff. Raises only on truly unexpected exceptions."""
    source_id = schedule_data["source_id"]
    source_url = schedule_data["url"]
    record_folder_name  = schedule_data["record_folder_name"]

    with recording_lock:
        # 1 Same source_id already running → already in good state.
        if source_id in active_recordings:
            logger.warning(f"Recording already running for source_id {source_id}")
            existing_pid = active_recordings[source_id]["process"].pid
            update_recording_status_on_schedule_db(source_id, "running", "Recording already active", pid=existing_pid)
            return True

        # 1b Concurrent start in flight → another thread will populate
        # active_recordings. Return True so the caller doesn't count this as
        # a failure; the *other* call's outcome is the source of truth.
        if source_id in _starting_sources:
            logger.info(f"Recording start already in progress for source_id {source_id} — skipping concurrent start")
            return True

        # 2 Same source_url already running → terminate old
        for sid, info in list(active_recordings.items()):
            if info["source_url"] == source_url:
                old_proc = info["process"]
                logger.warning(f"Duplicate source detected ({source_url}). Terminating old recording (schedule {sid})")
                try:
                    old_proc.terminate()
                    old_proc.wait(timeout=5)
                except Exception:
                    old_proc.kill()
                del active_recordings[sid]
                break

        _starting_sources.add(source_id)

    try:
        _start_recording_inner(schedule_data, multiDay, cached_codec)
    finally:
        with recording_lock:
            _starting_sources.discard(source_id)
    # Inner may have bailed (folder error, yt-dlp returned None, Popen failed
    # silently) without raising — the only honest signal is whether the
    # process is now in active_recordings.
    return source_id in active_recordings


def _start_recording_inner(schedule_data, multiDay, cached_codec=None):
    """Slow-I/O body of start_recording. Called only while source_id is in
    _starting_sources so concurrent callers no-op cleanly."""
    source_id = schedule_data["source_id"]
    source_url = schedule_data["url"]
    record_folder_name = schedule_data["record_folder_name"]

    base_folder = get_setting("recording_folder", "/mnt/RECORD")  # Match command's base folder
    chunk_duration = int(get_setting("chunk_duration", 20))  # Match command's hls_time
    duration = str(chunk_duration)

    # Full path for this source
    source_folder = os.path.join(base_folder, record_folder_name)
    # Ensure base folder exists
    try:
        os.makedirs(source_folder, exist_ok=True)
    except (PermissionError, OSError) as e:
        logger.error(f"[START] Cannot create recording folder '{source_folder}': {e}")
        update_recording_status_on_schedule_db(source_id, "error", f"Folder error: {e}")
        return



    # Create today's date folder inside source_folder
    now = datetime.now()
    today = now.date()
    tomorrow = today + timedelta(days=1)

    # Always create today's folder (safe)
    today_folder = os.path.join(source_folder, today.strftime("%Y%m%d"))
    os.makedirs(today_folder, exist_ok=True)

    # Pre-create tomorrow's folder IF recording ends on or after tomorrow
    if multiDay:
        tomorrow_folder = os.path.join(source_folder, tomorrow.strftime("%Y%m%d"))
        os.makedirs(tomorrow_folder, exist_ok=True)
        logging.info(f"Pre-created tomorrow's folder: {tomorrow_folder}")

    # Live HLS output folder — second ffmpeg output below produces a rolling
    # ~6-minute MPEG-TS HLS playlist here so /api/recordings can serve true
    # live playback without per-viewer tail/pipe ffmpeg.
    live_folder = os.path.join(source_folder, "live")
    os.makedirs(live_folder, exist_ok=True)

    # Hour-bucketed naming: ffmpeg's segment muxer will open today_folder/HH00.mp4
    # at launch (we pass %H00.mp4 below). If that file already exists, it's a
    # carry-over from a previous run that crashed mid-hour — clean exits roll
    # into the NEXT hour's file (HH+1, 00), they never reopen the same one.
    # Rename it to HH00_p<N>.mp4 so the fresh run gets an empty HH00.mp4, and
    # record both parts in HH00.hour.json so the player bar can show the gap.
    current_hour = now.hour
    _rename_head_to_part(today_folder, current_hour)
    _append_hour_part(today_folder, current_hour,
                      f"{current_hour:02d}00.mp4", ended_reason="live")


    # yt-dlp pipe: for YouTube sources we run yt-dlp as a sidecar that writes
    # the live MPEG-TS stream to stdout, and ffmpeg reads it from stdin via
    # pipe:0. This bypasses ffmpeg's HLS demuxer entirely, which can't parse
    # YouTube's variant playlist responses (they return raw TS instead of
    # m3u8 — error=End of file, output stalled, watchdog kill loop).
    yt_cmd = None
    if is_youtube_url(source_url):
        # For channel-shape URLs (@handle, /channel/UCxxx, /c/Name, /user/Name)
        # the live broadcast video can rotate between sessions — resolve to the
        # current live watch URL before handing off to yt-dlp. If resolution
        # fails we return False so the supervisor's exponential backoff kicks
        # in (the channel may just be briefly offline between broadcasts).
        if is_youtube_channel_url(source_url):
            resolved = resolve_channel_to_live_watch_url(source_url)
            if not resolved:
                logger.error(f"No live broadcast found for channel {source_url}; aborting start")
                return False
            logger.info(f"Channel {source_url} → live broadcast {resolved}")
            effective_url = resolved
        else:
            effective_url = source_url
        logger.info(f"YouTube source detected — using yt-dlp pipe for {effective_url}")
        # Cookie-authenticated extraction with n-challenge solving via node.
        # This gives a Premium-account-equivalent CDN playlist (no DAI / ad
        # insertions / discontinuity markers from server-side ads). Without
        # cookies+JS-runtime, YouTube either inserts ads or refuses formats
        # ("No video formats found!" loop) — both bad for clean recording.
        #
        # Required for this path to work:
        #   pip install secretstorage yt-dlp-ejs
        #   nodejs in PATH  (yt-dlp finds it via shutil.which)
        # All three are checked at runtime; if anything is missing we fall
        # back to anonymous android extraction, which records public streams
        # fine but will pick up ad segments inserted by YouTube DAI.
        #
        # Client order is deliberate:
        #   tv, mweb, web → accept cookies; need n-challenge (node solves it).
        #   android, ios  → ignore cookies; useful only as anonymous fallback.
        yt_cmd = [
            "yt-dlp",
            "--quiet", "--no-warnings",
            "--js-runtimes", "node",
            "-f", "best[protocol^=m3u8][height<=720]"
                  "/best[height<=720]"
                  "/best[protocol^=m3u8]"
                  "/best",
            "--extractor-args", "youtube:player_client=tv,mweb,web,android,ios",
            "--retries", "infinite",
            "--fragment-retries", "infinite",
            "--retry-sleep", "1",
            "-o", "-",
            effective_url,
        ]
        browser = (get_setting("ytdlp_cookies_from_browser") or "").strip()
        cookiefile = (get_setting("ytdlp_cookies_file") or "").strip()
        if browser:
            yt_cmd[1:1] = ["--cookies-from-browser", browser]
            logger.info("YouTube: cookies enabled (browser=%s) + node JS runtime", browser)
        elif cookiefile:
            yt_cmd[1:1] = ["--cookies", cookiefile]
            logger.info("YouTube: cookies enabled (file=%s) + node JS runtime", cookiefile)
        else:
            logger.info("YouTube: no cookies configured — anonymous extraction")
        ingest_url = "pipe:0"
        aspect_bsf = ["-aspect", "16:9"]
        audio_codec = None
        mp4_audio_flags = ["-c:a", "aac", "-b:a", "128k", "-ar", "48000", "-ac", "1"]
    else:
        ingest_url = source_url
        is_udp = source_url.lower().startswith("udp://")
        if is_udp:
            # UDP multicast: skip video codec probe (ffprobe can block for 15 s
            # waiting for multicast data; ffmpeg with -c:v copy doesn't need it).
            # Audio probe uses a short timeout (8 s) to check whether the stream's
            # MPEG-TS PMT carries valid sample_rate/channels for the audio PID.
            # Some UDP streams declare an audio program in the PMT but never send
            # actual audio packets, or carry MP3 with sample_rate=0/channels=0.
            # In those cases detect_audio_codec returns None and we disable audio
            # entirely (mp4_audio_flags=["-an"]) to avoid the ffmpeg filter graph
            # crash (time_base=1/0 in the abuffer when sample_rate=0).
            codec = None
            audio_codec = detect_audio_codec(source_url, timeout_sec=8)
            if audio_codec is None:
                # Live probe failed (timeout / no multicast route at startup).
                # Fall back to probing local files (TS segments then closed MP4
                # archives) which don't require joining the multicast group.
                fallback = _detect_audio_from_segments(live_folder, source_folder)
                if fallback:
                    audio_codec = fallback
                    logger.info(f"UDP source — live probe failed, TS segment fallback: audio={audio_codec}")
                else:
                    logger.info(f"UDP source — no valid audio detected, recording video-only")
            if audio_codec:
                logger.info(f"UDP source — audio={audio_codec}")
        else:
            # Codec lookup order: caller-provided → DB cache → live ffprobe.
            # The supervisor/gap-checker restart paths don't pass cached_codec, so
            # we fall back to the DB row (populated on first probe) to avoid paying
            # 15 s of ffprobe latency on every crash restart.
            codec = cached_codec if (cached_codec and cached_codec not in ('NA', 'none', '')) else None
            if codec:
                logger.info(f"Using caller-provided codec '{codec}' for {source_url}")
            else:
                row = query_db("SELECT codec FROM input_sources WHERE id=?", [source_id], one=True)
                db_codec = row["codec"] if row else None
                if db_codec and db_codec not in ('NA', 'none', ''):
                    codec = db_codec
                    logger.info(f"Using DB-cached codec '{codec}' for {source_url}")
            if not codec:
                codec = detect_stream_codec(source_url)
                if codec:
                    execute_db("UPDATE input_sources SET codec=? WHERE id=?", [codec, source_id])
            audio_codec = detect_audio_codec(source_url)
        aspect_bsf = get_aspect_ratio_bsf(codec)
        # audio_codec is None → no usable audio (broken PMT or no audio stream);
        # use -an so ffmpeg doesn't crash on a filter graph with sample_rate=0.
        # All other codecs (MP2, MP3, AAC, AC-3) → transcode to AAC mono 48kHz
        # for guaranteed browser compatibility in both MP4 and HLS containers.
        if audio_codec is None:
            mp4_audio_flags = ["-an"]
        else:
            mp4_audio_flags = ["-c:a", "aac", "-b:a", "128k", "-ar", "48000", "-ac", "1"]

    # HLS audio: always AAC mono 48kHz. Disable only when source has no valid audio.
    hls_audio_flags = (
        ["-an"] if (audio_codec is None and yt_cmd is None)
        else ["-c:a", "aac", "-b:a", "128k", "-ar", "48000", "-ac", "1"]
    )

    is_youtube_source = yt_cmd is not None
    is_udp_source = source_url.lower().startswith("udp://")
    if is_youtube_source:
        input_flags = [
            "-fflags", "+discardcorrupt+genpts",
            "-analyzeduration", "1000000",
            "-probesize", "1000000",
        ]
    else:
        input_flags = get_input_flags_for_url(ingest_url)
    diag_flags = ["-loglevel", "info", "-nostats"] if (is_youtube_source or is_udp_source) else []

    # When both outputs need the same AAC transcode, use the tee muxer so
    # audio is decoded and encoded only once, then the encoded stream fans out
    # to both the segment muxer and the HLS muxer.
    _AAC_FLAGS = ["-c:a", "aac", "-b:a", "128k", "-ar", "48000", "-ac", "1"]
    _use_tee = (mp4_audio_flags == _AAC_FLAGS and hls_audio_flags == _AAC_FLAGS)

    if _use_tee:
        _seg_opts = (
            "f=segment:segment_time=3600:segment_atclocktime=1"
            ":reset_timestamps=1:segment_format=mp4"
            ":strftime=1"
        )
        _hls_opts = (
            "f=hls:hls_time=600:hls_list_size=6"
            ":hls_flags=delete_segments+omit_endlist+independent_segments+temp_file"
            f":hls_segment_filename={source_folder}/live/seg_%05d.ts"
        )
        cmd = [
            "ffmpeg", "-nostdin", "-y",
            *diag_flags, *input_flags,
            "-i", ingest_url,
            "-map", "0",
            "-c:v", "copy",
            *_AAC_FLAGS,
            *aspect_bsf,
            "-f", "tee",
            f"[{_seg_opts}]{source_folder}/%Y%m%d/%H00.mp4|[{_hls_opts}]{source_folder}/live/live.m3u8",
        ]
    else:
        cmd = [
            "ffmpeg",
            "-nostdin",
            "-y",
            *diag_flags,
            *input_flags,
            "-i", ingest_url,

            # Output 1: hourly MP4 archive — regular (non-fragmented) MP4, moov at end.
            # ffmpeg writes mdat body first, appends moov when segment closes.
            # Completed segments are valid seekable MP4s; a background faststart
            # thread moves moov to front shortly after rotation.
            "-map", "0",
            "-c:v", "copy",
            *mp4_audio_flags,
            *aspect_bsf,
            "-f", "segment",
            "-segment_time", "3600",
            "-segment_atclocktime", "1",
            "-reset_timestamps", "1",
            "-segment_format", "mp4",
            "-strftime", "1",
            "-strftime_mkdir", "1",
            "-flush_packets", "1",
            f"{source_folder}/%Y%m%d/%H00.mp4",

            # Output 2: live HLS rolling window.
            "-map", "0",
            "-c:v", "copy",
            *hls_audio_flags,
            *aspect_bsf,
            "-f", "hls",
            "-hls_time", "600",
            "-hls_list_size", "6",
            "-hls_flags", "delete_segments+omit_endlist+independent_segments+temp_file",
            "-hls_segment_filename", f"{source_folder}/live/seg_%05d.ts",
            f"{source_folder}/live/live.m3u8",
        ]

    #GPU recording command
    cmd_gpu_rec = [
        "ffmpeg",
        "-nostdin",
        "-y",
        "-timeout", "5000000",
        "-fflags", "+discardcorrupt",
        "-analyzeduration", "1000000",
        "-probesize", "500000",
        "-i", source_url,
        "-vf",
        "drawtext=fontfile=/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf:"
        "text='%{localtime}':"
        "fontcolor=white:fontsize=24:box=1:boxcolor=black@0.5:boxborderw=5:"
        "x=10:y=10",

        "-c:v", "h264_nvenc",
        "-preset", "p4",
        "-rc", "vbr",
        "-b:v", "900k",
        "-maxrate", "1100k",
        "-bufsize", "1800k",

        # REMOVED: -vsync cfr  ← this was breaking segment alignment
        
        "-g", "50",                       # ADDED: keyframe every 50 frames (~2s at 25fps)
        "-keyint_min", "50",              # ADDED: minimum keyframe interval (force clean cuts)
        "-sc_threshold", "0",             # ADDED: disable scene-change keyframes (keeps GOP strict)
        "-forced-idr", "1",               # ADDED: force IDR frames at segment boundaries (nvenc specific)

        "-c:a", "aac",
        "-b:a", "128k",
        "-af", "aresample=async=1",

        "-aspect", "16:9",
        "-f", "segment",
        "-segment_time", "3600",
        "-segment_atclocktime", "1",
        "-reset_timestamps", "1",
        "-segment_format", "mp4",
        "-segment_format_options",
        "movflags=+frag_keyframe+empty_moov+default_base_moof",
        "-strftime", "1",
        "-strftime_mkdir", "1",
        "-flush_packets", "1",
        "%Y%m%d/%H00.mp4",
    ]

    logging.info(f"🎬 Starting HLS recording for {source_url} "
                 f"(s, folder={source_folder})")

    # YouTube → both yt-dlp and ffmpeg stderr append to Logs/ffmpeg_yt_<src>.log
    # UDP    → ffmpeg stderr appends to Logs/ffmpeg_udp_<src>.log
    # Both give per-source diagnostic files for crash/stall/restart analysis.
    stderr_sink = subprocess.DEVNULL
    stderr_fh = None
    if is_youtube_source:
        yt_log_path = os.path.join(log_dir, f"ffmpeg_yt_{record_folder_name}.log")
        try:
            stderr_fh = open(yt_log_path, "a", buffering=1)
            stderr_fh.write(
                f"\n=== start {datetime.now().isoformat()} "
                f"url={source_url} ===\n"
            )
            stderr_fh.flush()
            stderr_sink = stderr_fh
        except OSError as e:
            logger.warning(f"Could not open YouTube ffmpeg log {yt_log_path}: {e}")
            stderr_sink = subprocess.DEVNULL
    elif is_udp_source:
        udp_log_path = os.path.join(log_dir, f"ffmpeg_udp_{record_folder_name}.log")
        try:
            stderr_fh = open(udp_log_path, "a", buffering=1)
            stderr_fh.write(
                f"\n=== start {datetime.now().isoformat()} "
                f"url={source_url} ===\n"
            )
            stderr_fh.flush()
            stderr_sink = stderr_fh
        except OSError as e:
            logger.warning(f"Could not open UDP ffmpeg log {udp_log_path}: {e}")
            stderr_sink = subprocess.DEVNULL

    # Spawn yt-dlp sidecar first if this is a YouTube source; its stdout
    # becomes ffmpeg's stdin.
    yt_proc = None
    if yt_cmd is not None:
        logger.info(f"[YT-PIPE] launching: {' '.join(yt_cmd[:6])} ... {source_url}")
        try:
            yt_proc = subprocess.Popen(
                yt_cmd,
                stdout=subprocess.PIPE,
                stderr=stderr_sink,
                stdin=subprocess.DEVNULL,
                close_fds=True,
            )
        except (OSError, FileNotFoundError) as e:
            logger.error(f"[YT-PIPE] failed to spawn yt-dlp: {e}")
            if stderr_fh is not None:
                try: stderr_fh.close()
                except OSError: pass
            update_recording_status_on_schedule_db(
                source_id, "error", f"yt-dlp spawn failed: {e}"
            )
            return

    logging.info(f"🎬 Starting HLS recording for {source_url} "
                 f"(folder={source_folder})")

    try:
        process = subprocess.Popen(
            cmd,
            cwd=source_folder,
            stdin=yt_proc.stdout if yt_proc else subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=stderr_sink,
            text=True,
            close_fds=True,
        )
    except Exception as e:
        logger.error(f"[FFMPEG] failed to spawn: {e}")
        if yt_proc is not None:
            try: yt_proc.terminate()
            except OSError: pass
        if stderr_fh is not None:
            try: stderr_fh.close()
            except OSError: pass
        update_recording_status_on_schedule_db(source_id, "error", f"ffmpeg spawn failed: {e}")
        return

    # Transfer pipe ownership to ffmpeg's child — without this, our copy of
    # the read end keeps the pipe alive after yt-dlp dies, so ffmpeg never
    # sees EOF.
    if yt_proc is not None and yt_proc.stdout is not None:
        try:
            yt_proc.stdout.close()
        except OSError:
            pass

    # Same for the stderr log file handle.
    if stderr_fh is not None:
        try:
            stderr_fh.close()
        except OSError:
            pass

    slot_start = time.time()
    try:
        io_baseline = psutil.Process(process.pid).io_counters().write_bytes
    except Exception:
        io_baseline = 0

    now_dt = datetime.now()
    with recording_lock:
        active_recordings[source_id] = {
            "process": process,
            "ytdlp_process": yt_proc,
            "source_url": source_url,
            "hls_time": int(duration),
            "output_dir": source_folder,
            "started_at": slot_start,
            "io_write_baseline": io_baseline,
            # per-hour segment tracking — resets at each HHMM boundary
            "seg_io_baseline": io_baseline,
            "seg_hour": now_dt.hour,
        }
        recording_schedules[source_id] = (schedule_data, multiDay)

    _save_pid(source_id, process.pid)
    update_recording_status_on_schedule_db(
        source_id, "running", "Recording started successfully", pid=process.pid
    )


#--------------------schedule logic--------------------

DAY_INDEX = {
    "mon": 0, "tue": 1, "wed": 2,
    "thu": 3, "fri": 4, "sat": 5, "sun": 6
}
DAY_NAME = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
SECONDS_IN_DAY = 86400
SECONDS_IN_WEEK = 7 * SECONDS_IN_DAY

# Pre-roll: launch ffmpeg this many seconds *before* a slot's wall-clock start.
# Goal: by the time the slot actually begins, ffmpeg has finished probing the
# input and -segment_atclocktime can cut a fresh segment file at the boundary
# whose first packet IS the boundary, not (boundary + probe_latency). The
# pre-roll window's content lands in a throwaway file (named by HHMM at the
# pre-roll moment) and is deleted by _cron_cleanup_preroll for hour-aligned
# slot starts.
PREROLL_SEC = 30


def _cron_cleanup_preroll(source_id, record_folder_name, preroll_hhmm):
    """Delete the pre-roll throwaway content for a hour-aligned slot. Fires
    ~60 s after slot start so the segment muxer has already rotated at the
    hour boundary and the pre-roll file is closed.

    With hour-bucketed naming, the pre-roll file lives in the PREVIOUS hour's
    bucket: a slot starting at 23:00 has its pre-roll ffmpeg open
    YYYYMMDD/2200.mp4 (or a 2200_p<N>.mp4 if 2200.mp4 already existed). We
    find the throwaway by looking up parts of hour HH-1 whose actual_start
    falls in the 90 s window before the slot start. Legacy HHMM.mp4 files
    are also cleaned via the original filename match as a fallback.
    """
    recording_folder = get_setting("recording_folder", "/mnt/RECORD")
    now = datetime.now()
    slot_hour = now.hour  # slot started at top of this hour
    if slot_hour == 0:
        prev_hour = 23
        prev_day = now - timedelta(days=1)
    else:
        prev_hour = slot_hour - 1
        prev_day = now
    date_folder = os.path.join(recording_folder, record_folder_name,
                               prev_day.strftime("%Y%m%d"))
    if not os.path.isdir(date_folder):
        return

    def _delete_file_with_sidecars(path):
        for p in (path, path + ".meta.json", path + ".nomoov"):
            if os.path.exists(p):
                try:
                    os.remove(p)
                except OSError as exc:
                    logger.warning(f"[PREROLL] Failed to delete {p}: {exc}")

    # Legacy path: an old recording named e.g. 2259.mp4 (HHMM, not hour-bucketed).
    legacy_target = os.path.join(date_folder, f"{preroll_hhmm}.mp4")
    if os.path.exists(legacy_target):
        _delete_file_with_sidecars(legacy_target)
        logger.info(f"[PREROLL] Deleted legacy pre-roll file: {legacy_target}")
        # fall through — a fresh hour.json-tracked part may also exist.

    # Hour-bucketed path: drop parts of prev_hour whose actual_start is in
    # the pre-roll window (slot_start − 90 s .. slot_start).
    slot_start_dt = now.replace(minute=0, second=0, microsecond=0)
    slot_start_unix = slot_start_dt.timestamp()
    data = _read_hour_meta(date_folder, prev_hour)
    parts = data.get("parts", [])
    if not parts:
        return
    to_drop = []
    for p in parts:
        asu = p.get("actual_start_unix")
        if isinstance(asu, (int, float)) and slot_start_unix - 90 <= asu < slot_start_unix:
            to_drop.append(p)
    if not to_drop:
        return
    for p in to_drop:
        fname = p.get("file")
        if not fname:
            continue
        target = os.path.join(date_folder, fname)
        _delete_file_with_sidecars(target)
        logger.info(f"[PREROLL] Cleaned pre-roll part: {target}")
    with _hour_meta_lock:
        data = _read_hour_meta(date_folder, prev_hour)
        data["parts"] = [p for p in data.get("parts", []) if p not in to_drop]
        _write_hour_meta(date_folder, prev_hour, data)
    return

def time_to_seconds(t):
    h, m, s = map(int, t.split(":"))
    if h == 24:  # 24:00:00 → next day
        return SECONDS_IN_DAY
    return h * 3600 + m * 60 + s

def _is_in_active_slot(schedule_slots_json):
    """Return True if the current time falls within any scheduled slot."""
    try:
        schedule = json.loads(schedule_slots_json) if isinstance(schedule_slots_json, str) else schedule_slots_json
        if not schedule:
            return False
        intervals = build_week_intervals(schedule)
        if not intervals:
            return False
        merged = merge_intervals(intervals)
        if is_full_week(merged):
            return True
        now_sec = now_week_seconds()
        return any(start <= now_sec < end for start, end in merged)
    except Exception:
        return False


def now_week_seconds():
    now = datetime.now()
    day_idx = now.weekday()  # mon=0 .. sun=6 (matches your DAY_INDEX)
    return day_idx * SECONDS_IN_DAY + (
        now.hour * 3600 + now.minute * 60 + now.second
    )


def build_week_intervals(schedule):
    intervals = []

    for day, ranges in schedule.items():
        base = DAY_INDEX[day] * SECONDS_IN_DAY

        for r in ranges:
            start = base + time_to_seconds(r["from"])
            end = base + time_to_seconds(r["to"])
            intervals.append((start, end))

    return sorted(intervals)

def merge_intervals(intervals):
    if not intervals:
        return []

    merged = [intervals[0]]

    for start, end in intervals[1:]:
        last_start, last_end = merged[-1]

        #  Touching or overlapping → merge
        if start <= last_end:
            merged[-1] = (last_start, max(last_end, end))
        else:
            merged.append((start, end))

    return merged

def is_full_week(intervals):
    return len(intervals) == 1 and intervals[0] == (0, SECONDS_IN_WEEK)

def re_schedule_recording(re_schedule_data):
    source_id = re_schedule_data["source_id"]
    source_name = re_schedule_data["source_name"]
    schedule = re_schedule_data["schedule_slots"]

    if isinstance(schedule, str):
        schedule = json.loads(schedule)

    logger.info("[RE-SCHEDULE] Updating schedule | source=%s", source_name)

    # ---- Cleanup existing scheduler jobs ----
    for job in scheduler.get_jobs():
        if (job.id.startswith(f"start_{source_id}_") or
            job.id.startswith(f"stop_{source_id}_") or
            job.id.startswith(f"cleanup_{source_id}_")):
            try:
                scheduler.remove_job(job.id)
            except JobLookupError:
                # Already removed by a concurrent re-schedule — fine.
                pass

    # ---- Build & merge intervals ----
    intervals = build_week_intervals(schedule)
    merged = merge_intervals(intervals)
    now_sec = now_week_seconds()

    # --------------------------------------------------
    # CASE 1: No slots → stop everything
    # --------------------------------------------------
    if not merged:
        logger.info("[RE-SCHEDULE] No slots → stopping | source=%s", source_name)
        if source_id in active_recordings:
            stop_recording(re_schedule_data)
        return

    # --------------------------------------------------
    # CASE 2: 24x7 schedule
    # --------------------------------------------------
    if is_full_week(merged):
        logger.info("[RE-SCHEDULE] 24x7 active | source=%s", source_name)

        if source_id not in active_recordings:
            start_recording(re_schedule_data, multiDay=True)
        else:
            logger.info("[RE-SCHEDULE] Already recording | source=%s", source_name)

        return  # no stop jobs for 24x7

    # --------------------------------------------------
    # CASE 3: Timed schedules
    # --------------------------------------------------
    active_interval = None

    for idx, (start, end) in enumerate(merged):
        start_day = (start // SECONDS_IN_DAY) % 7
        start_sec = start % SECONDS_IN_DAY
        end_day = (end // SECONDS_IN_DAY) % 7
        end_sec = end % SECONDS_IN_DAY

        # Handle 24:00 safely
        if end_sec == SECONDS_IN_DAY:
            end_sec = 0
            end_day = (end_day + 1) % 7

        sh, sm, ss = start_sec // 3600, (start_sec % 3600) // 60, start_sec % 60
        eh, em, es = end_sec // 3600, (end_sec % 3600) // 60, end_sec % 60

        multi_day = start_day != end_day

        # Pre-roll: fire START cron PREROLL_SEC before slot start so ffmpeg
        # is warm by the time the slot actually begins.
        preroll_total = (start - PREROLL_SEC) % SECONDS_IN_WEEK
        preroll_day = (preroll_total // SECONDS_IN_DAY) % 7
        preroll_sec_in_day = preroll_total % SECONDS_IN_DAY
        psh = preroll_sec_in_day // 3600
        psm = (preroll_sec_in_day % 3600) // 60
        pss = preroll_sec_in_day % 60
        preroll_hhmm = f"{psh:02d}{psm:02d}"

        # START job (at pre-roll time)
        scheduler.add_job(
            _cron_start_recording,
            CronTrigger(day_of_week=preroll_day, hour=psh, minute=psm, second=pss),
            args=[re_schedule_data, multi_day],
            id=f"start_{source_id}_{idx}",
            replace_existing=True,
            misfire_grace_time=600,
            coalesce=True,
        )

        # CLEANUP job — only schedule for hour-aligned slot starts (pre-roll
        # file is a pure throwaway). For non-aligned slot starts, the
        # pre-roll file also contains valid post-start content, so we leave it.
        if start_sec % 3600 == 0:
            cleanup_total = (start + 60) % SECONDS_IN_WEEK
            cleanup_day = (cleanup_total // SECONDS_IN_DAY) % 7
            cleanup_sec_in_day = cleanup_total % SECONDS_IN_DAY
            csh = cleanup_sec_in_day // 3600
            csm = (cleanup_sec_in_day % 3600) // 60
            css = cleanup_sec_in_day % 60
            scheduler.add_job(
                _cron_cleanup_preroll,
                CronTrigger(day_of_week=cleanup_day, hour=csh, minute=csm, second=css),
                args=[source_id, re_schedule_data["record_folder_name"], preroll_hhmm],
                id=f"cleanup_{source_id}_{idx}",
                replace_existing=True,
                misfire_grace_time=600,
                coalesce=True,
            )

        # STOP job
        scheduler.add_job(
            stop_recording,
            CronTrigger(day_of_week=end_day, hour=eh, minute=em, second=es),
            args=[re_schedule_data],
            id=f"stop_{source_id}_{idx}",
            replace_existing=True,
            misfire_grace_time=600,
            coalesce=True,
        )

        logger.info(
            "[RE-SCHEDULE] Slot | source=%s | %s %02d:%02d:%02d → %s %02d:%02d:%02d | preroll %s %02d:%02d:%02d",
            source_name,
            DAY_NAME[start_day], sh, sm, ss,
            DAY_NAME[end_day], eh, em, es,
            DAY_NAME[preroll_day], psh, psm, pss,
        )

        # Detect currently active interval
        if start <= now_sec < end:
            active_interval = (end, multi_day)

    # --------------------------------------------------
    # CASE 4: Active slot handling
    # --------------------------------------------------
    if active_interval:
        end_sec, multi_day = active_interval

        if source_id not in active_recordings:
            logger.info("[RE-SCHEDULE] Immediate start | source=%s", source_name)
            _clear_restart_state(source_id)
            start_recording(re_schedule_data, multiDay=multi_day)
        else:
            # Source is running within the new slot. Stop the old process and
            # restart with the updated schedule data so the supervisor and
            # gap-checker use the correct new slot boundaries.
            logger.info("[RE-SCHEDULE] Schedule updated — restarting recording | source=%s", source_name)
            stop_recording(re_schedule_data)
            _clear_restart_state(source_id)
            start_recording(re_schedule_data, multiDay=multi_day)
    else:
        # No active slot → ensure stopped
        if source_id in active_recordings:
            logger.info("[RE-SCHEDULE] Outside slots → stopping | source=%s", source_name)
            stop_recording(re_schedule_data)

    # Always update recording_schedules with the latest schedule data so the
    # gap-checker and supervisor use correct slot boundaries after a change.
    with recording_lock:
        recording_schedules[source_id] = (re_schedule_data, active_interval[1] if active_interval else False)



def _cron_start_recording(schedule_data, multi_day):
    """APScheduler wrapper: clears stale restart state before starting a new slot."""
    _clear_restart_state(schedule_data.get("source_id"))
    start_recording(schedule_data, multi_day)


def schedule_recording(schedule_data, cached_codec=None):
    source_id = schedule_data["source_id"]
    schedule = schedule_data["schedule_slots"]

    if isinstance(schedule, str):
        schedule = json.loads(schedule)


    intervals = build_week_intervals(schedule)
    merged = merge_intervals(intervals)

    # 24x7 recording
    if is_full_week(merged):
        logger.info("[SCHEDULER] 24x7 recording started | source=%s", schedule_data["source_name"])
        _clear_restart_state(source_id)
        # Always register in recording_schedules BEFORE starting so the gap-checker
        # monitors this source even if start_recording fails (e.g. stream unavailable
        # at startup). Without this, a failed 24/7 start is never retried.
        with recording_lock:
            recording_schedules[source_id] = (schedule_data, True)
        start_recording(schedule_data, multiDay=True, cached_codec=cached_codec)
        return

    now_sec = now_week_seconds()

    for idx, (start, end) in enumerate(merged):
        start_day = (start // SECONDS_IN_DAY) % 7
        start_sec = start % SECONDS_IN_DAY

        end_day = (end // SECONDS_IN_DAY) % 7
        end_sec = end % SECONDS_IN_DAY

        #  Handle 24:00:00 safely
        if end_sec == SECONDS_IN_DAY:
            end_sec = 0
            end_day = (end_day + 1) % 7

        sh = start_sec // 3600
        sm = (start_sec % 3600) // 60
        ss = start_sec % 60

        eh = end_sec // 3600
        em = (end_sec % 3600) // 60
        es = end_sec % 60

        multi_day = start_day != end_day

        # Pre-roll: fire START cron PREROLL_SEC before slot start so ffmpeg is
        # warm by the time the slot actually begins.
        preroll_total = (start - PREROLL_SEC) % SECONDS_IN_WEEK
        preroll_day = (preroll_total // SECONDS_IN_DAY) % 7
        preroll_sec_in_day = preroll_total % SECONDS_IN_DAY
        psh = preroll_sec_in_day // 3600
        psm = (preroll_sec_in_day % 3600) // 60
        pss = preroll_sec_in_day % 60
        preroll_hhmm = f"{psh:02d}{psm:02d}"

        logger.info("[SCHEDULER] START | source=%s | day=%s | time=%02d:%02d:%02d | preroll=%s %02d:%02d:%02d | multi_day=%s",
                    schedule_data["source_name"], DAY_NAME[start_day], sh, sm, ss,
                    DAY_NAME[preroll_day], psh, psm, pss, multi_day)
        scheduler.add_job(
            _cron_start_recording,
            CronTrigger(day_of_week=preroll_day, hour=psh, minute=psm, second=pss),
            args=[schedule_data, multi_day],
            id=f"start_{source_id}_{idx}",
            replace_existing=True,
            misfire_grace_time=600,
            coalesce=True,
        )

        # Pre-roll cleanup: only schedule for hour-aligned slot starts, where
        # the pre-roll file is a pure throwaway (no schedule content). For
        # non-aligned starts (e.g., 07:30), the pre-roll file would also
        # contain valid post-start content, so we leave it alone.
        if start_sec % 3600 == 0:
            cleanup_total = (start + 60) % SECONDS_IN_WEEK
            cleanup_day = (cleanup_total // SECONDS_IN_DAY) % 7
            cleanup_sec_in_day = cleanup_total % SECONDS_IN_DAY
            csh = cleanup_sec_in_day // 3600
            csm = (cleanup_sec_in_day % 3600) // 60
            css = cleanup_sec_in_day % 60
            scheduler.add_job(
                _cron_cleanup_preroll,
                CronTrigger(day_of_week=cleanup_day, hour=csh, minute=csm, second=css),
                args=[source_id, schedule_data["record_folder_name"], preroll_hhmm],
                id=f"cleanup_{source_id}_{idx}",
                replace_existing=True,
                misfire_grace_time=600,
                coalesce=True,
            )

        logger.info("[SCHEDULER] STOP  | source=%s | day=%s | time=%02d:%02d:%02d",schedule_data["source_name"], DAY_NAME[end_day],eh, em, es )
        scheduler.add_job(
            stop_recording,
            CronTrigger(day_of_week=end_day, hour=eh, minute=em, second=es),
            args=[schedule_data],
            id=f"stop_{source_id}_{idx}",
            replace_existing=True,
            misfire_grace_time=600,
            coalesce=True,
        )

        # immediate start if now is inside interval
        if start <= now_sec < end:
            logger.info("[SCHEDULER] IMMEDIATE START | source=%s (inside active slot)",schedule_data["source_name"])
            _clear_restart_state(source_id)
            with recording_lock:
                recording_schedules[source_id] = (schedule_data, multi_day)
            start_recording(schedule_data, multiDay=multi_day, cached_codec=cached_codec)

    # Pre-register in recording_schedules so the gap-checker monitors this source
    # even before the first cron job fires. Without this, sources whose slot hasn't
    # started yet are invisible to the gap-checker, so a failed cron start is never
    # retried until next week. The stored multi_day is a placeholder — the gap-checker
    # always calls _should_be_recording_now() to get the real value at restart time.
    with recording_lock:
        if source_id not in recording_schedules and merged:
            recording_schedules[source_id] = (schedule_data, False)


def resume_running_recordings():
    """Load all pending/running schedules and add them to APScheduler. on app startup"""
    # Kill any ffmpeg processes left over from the previous app run BEFORE
    # starting new ones. Without this, every restart accumulates orphan
    # processes writing to the same folders and competing for disk bandwidth.
    _kill_orphaned_processes()
    # Live-stream processes (browser player) don't survive app restarts either.
    _kill_all_live_processes()

    execute_db("""
        UPDATE schedules
        SET status = 'error', status_msg = 'App restarted — will auto-recover'
        WHERE status IN ('running', 'restarting')
    """)

    schedules = query_db("""
        SELECT s.id, s.source_id, s.schedule_slots,
               i.url, i.record_folder_name, i.name AS source_name, i.codec
        FROM schedules s
        JOIN input_sources i ON i.id = s.source_id
    """)

    logger.info(f"[STARTUP] Resuming {len(schedules)} schedules...")

    def _start_one(schedule):
        schedule_recording(schedule, cached_codec=schedule["codec"])

    total = len(schedules)
    with ThreadPoolExecutor(max_workers=8) as executor:
        futures = {executor.submit(_start_one, s): s["source_name"] for s in schedules}
        for i, future in enumerate(as_completed(futures), 1):
            name = futures[future]
            try:
                future.result()
                logger.info(f"[STARTUP] Scheduled {i}/{total}: {name}")
            except Exception as e:
                logger.error(f"[STARTUP] Failed to schedule {name}: {e}")

    logger.info("[STARTUP] All schedules loaded.")

def is_recording_stalled(output_dir, max_idle_sec):
    seg_files = glob.glob(os.path.join(output_dir, "**", "*" + SEGMENT_EXT), recursive=True)

    if not seg_files:
        return False  # stream may still be starting

    latest = max(seg_files, key=os.path.getmtime)
    age = time.time() - os.path.getmtime(latest)

    return age > max_idle_sec


    """
    Central FFmpeg monitoring loop.

    This function runs as a single background daemon thread and supervises
    all active FFmpeg recording processes stored in `active_recordings`.

    Responsibilities:
    - Periodically checks whether each FFmpeg process is still running.
    - Detects normal completion or unexpected termination using process exit codes.
    - Updates the database with the final recording status (completed / failed).
    - Monitors HLS output (.ts segment creation) as a heartbeat signal.
      If no new segments are written for a defined timeout, the recording is
      considered stalled (e.g., UDP stream freeze) and is forcefully stopped.
    - Cleans up `active_recordings` to prevent stale or orphaned processes.

    Design notes:
    - Uses a single supervisor thread for all recordings to minimize CPU usage.
    - Does NOT block on FFmpeg stdout/stderr.
    - Safe and scalable for dozens of concurrent multicast/UDP streams.
    - Intended to run for the lifetime of the application.

    This supervisor is started once at application startup.
    """
    """
def ffmpeg_supervisor():

    while True:
        time.sleep(2)

        for source_id, info in list(active_recordings.items()):
            proc = info["process"]
            output_dir = info["output_dir"]
            hls_time = info["hls_time"]

            # 1️⃣ Process exited → handle normally
            if proc.poll() is not None:
                exit_code = proc.returncode

                stderr_text = ""
                try:
                    stderr_text = proc.stderr.read() if proc.stderr else ""
                except Exception:
                    pass

                active_recordings.pop(source_id, None)

                if exit_code == 0:
                    status = "completed"
                    msg = "Recording finished normally"
                else:
                    status = "error"
                    msg = f"FFmpeg exited with code {exit_code}"

                update_recording_status_on_schedule_db(
                    source_id, status, msg, pid=0
                )
                continue

            # 2 Process alive → check TS heartbeat
            #max_idle = hls_time * 2 + 5
            #if max_idle < 60:
            #    max_idle = 60

            #if is_recording_stalled(output_dir, max_idle):
            #    proc.kill()
            #    active_recordings.pop(schedule_id, None)

            #    update_recording_status_on_schedule_db(
            #        schedule_id,
            #        "failed",
            #        "Stream stalled (no TS segments written)",
            #        pid=0
            #    )
    """

# ------------------- Flask Routes -------------------
@app.route("/")
def index():
    return render_template("index.html")

@app.route("/api/sources", methods=["GET", "POST", "DELETE"])
def api_sources():
    if request.method == "GET":
        with recording_lock:
            live_running_ids = set(active_recordings.keys())
        sources = query_db("SELECT * FROM input_sources ORDER BY id")
        for source in sources:
            active_schedules = query_db(
                "SELECT status, status_msg, schedule_slots FROM schedules WHERE source_id = ?",
                (source['id'], )
            )
            if active_schedules:
                row = active_schedules[0]
                source['status_msg'] = row['status_msg'] or ''
                if source['id'] in live_running_ids:
                    source['current_status'] = 'running'
                elif row['status'] == 'restarting':
                    source['current_status'] = 'restarting'
                else:
                    # Derive state from whether we are currently inside a slot:
                    #   inside slot  → should be recording but isn't → error
                    #   outside slot → slot ended normally / not yet started → completed
                    in_slot = _is_in_active_slot(row['schedule_slots'])
                    source['current_status'] = 'error' if in_slot else 'completed'
            else:
                source['current_status'] = 'not scheduled'
                source['status_msg'] = ''
        return jsonify(sources)

    if request.method == "POST":
        data = request.get_json()
        name = data["name"]
        url = data["url"]

        # Sanitize name for folder creation (keep alphanumeric, underscore, dash)
        safe_name = re.sub(r'[^A-Za-z0-9_-]', '', name.strip())
        

        # Insert first to get ID (so we can use it in folder name)
        cur = execute_and_return_cursor("INSERT INTO input_sources (name, record_folder_name, url) VALUES (?, ?, ?)",(name, "", url), )
        new_id = cur.lastrowid

        # Build record folder name using id and safe_name
        record_folder_name = safe_name
        # Update the record with folder name
        execute_db( "UPDATE input_sources SET record_folder_name = ? WHERE id = ?",(record_folder_name, new_id), )

        logger.info(f"➕ Source added: id={new_id}, name={name}, folder={record_folder_name}")
        return jsonify({"status": "added", "id": new_id, "record_folder_name": record_folder_name})



    if request.method == "DELETE":
        sid = request.args.get("id", type=int)
        execute_db("DELETE FROM input_sources WHERE id = ?", (sid,))
        logger.info(f"🗑️ Source deleted: id={sid}")
        return jsonify({"status": "deleted", "id": sid})


@app.route("/api/sources/<int:source_id>/reset_errors", methods=["POST"])
def reset_source_errors(source_id):
    """Clear the per-source restart backoff state so the next gap-check retries immediately."""
    _clear_restart_state(source_id)
    update_recording_status_on_schedule_db(source_id, "error", "Errors reset — will retry on next gap-check")
    logger.info(f"[RESET] Restart state cleared for source_id={source_id}")
    return jsonify({"status": "reset", "source_id": source_id})


@app.route("/api/schedules/<int:source_id>", methods=["GET", "POST"])
def api_schedule_for_source(source_id):

    if request.method == "GET":
        row = query_db("""
            SELECT schedule_slots
            FROM schedules
            WHERE source_id = ?
        """, [source_id], one=True)

        if not row or not row["schedule_slots"]:
            return jsonify({})  # no saved schedule

        return jsonify(json.loads(row["schedule_slots"]))

    if request.method == "POST":
        data = request.json

        query_db("""
            INSERT INTO schedules (source_id, schedule_slots, status)
            VALUES (?, ?, 'active')
            ON CONFLICT(source_id)
            DO UPDATE SET schedule_slots=excluded.schedule_slots
        """, [source_id, json.dumps(data)])


        #  Fetch updated schedule with source info
        schedule_data = query_db("""
            SELECT s.source_id, s.schedule_slots,
                   i.url, i.record_folder_name, i.name AS source_name
            FROM schedules s
            JOIN input_sources i ON i.id = s.source_id
            WHERE s.source_id = ?
        """, [source_id], one=True)

        #  Re-schedule immediately
        re_schedule_recording(schedule_data)

        return jsonify({"status": "ok"})

#not using this now
'''
@app.route("/api/schedules", methods=["GET", "POST", "DELETE"])
def api_schedules():
    if request.method == "GET":
        rows = query_db("""
            SELECT s.id, s.source_id, i.name as source_name, 
                   s.schedule_slots, s.status
            FROM schedules s
            JOIN input_sources i ON i.id = s.source_id
        """)
        return jsonify(rows)
    if request.method == "POST":
        data = request.get_json()
        cur = execute_and_return_cursor(
                "INSERT INTO schedules (source_id, status, pid) VALUES ( ?, ?, ?)",
                (data["source_id"],  "pending", 0)
        )
        new_id = cur.lastrowid
        # add job to schedule 
        job = {
            "id": new_id,
            "source_id": data["source_id"],
            "start_datetime": data["start_datetime"],
            "end_datetime": data["end_datetime"],
            "url": query_db("SELECT url FROM input_sources WHERE id=?", [data["source_id"]])[0]["url"],
            "record_folder_name": query_db("SELECT record_folder_name FROM input_sources WHERE id=?", [data["source_id"]])[0]["record_folder_name"]
        }
        add_recording_job(job)

        logger.info(f"📅 Schedule added: id={new_id}, source_id={data['source_id']}, {data['start_datetime']} → {data['end_datetime']}")
        return jsonify({"status": "added", "id": new_id})
    
    if request.method == "DELETE":
        sid = request.args.get("id", type=int)
        source_id = request.args.get("source_id", type=int)
        delete_all_flag = request.args.get("all") == "true"   # ← new line


        if delete_all_flag:                          # ← check here
            # Remove all scheduled jobs
            rows = query_db("SELECT id FROM schedules")
            for row in rows:
                for job_type in ["start", "stop"]:
                    job_id = f"{job_type}_{row['id']}"
                    if scheduler.get_job(job_id):
                        scheduler.remove_job(job_id)
                        logger.info(f"🧹 Removed scheduled job: {job_id}")

            execute_db("DELETE FROM schedules")

            logger.warning("💥 ALL schedules have been deleted!")
            return jsonify({"status": "deleted", "message": "All schedules removed"})
        
        elif sid:
            # ── Delete single schedule ──────────────────────
            for job_type in ["start", "stop"]:
                job_id = f"{job_type}_{sid}"
                if scheduler.get_job(job_id):
                    scheduler.remove_job(job_id)
                    logger.info(f"🧹 Removed scheduled job: {job_id}")

            execute_db("DELETE FROM schedules WHERE id = ?", (sid,))

            logger.info(f"🗑️ Schedule deleted: id={sid}")
            return jsonify({"status": "deleted", "id": sid})

        elif source_id:
            # ── Delete all schedules for source ─────────────
            rows = query_db(
                "SELECT id FROM schedules WHERE source_id = ?",
                (source_id,)
            )

            for row in rows:
                for job_type in ["start", "stop"]:
                    job_id = f"{job_type}_{row['id']}"
                    if scheduler.get_job(job_id):
                        scheduler.remove_job(job_id)
                        logger.info(f"🧹 Removed scheduled job: {job_id}")

            execute_db(
                "DELETE FROM schedules WHERE source_id = ?",
                (source_id,)
            )

            logger.info(f"🗑️ All schedules deleted for source_id={source_id}")
            return jsonify({"status": "deleted", "source_id": source_id})

        else:
            return jsonify({"error": "Missing id or source_id"}), 400

'''
# ------------------- Cookie browser detection + test -------------------
#
# These two endpoints back the Settings page's browser-cookies picker:
#   GET  /api/cookies/browsers — which browsers on this machine actually
#       have a cookie database we can pull from (no point listing browsers
#       the user doesn't have installed).
#   POST /api/cookies/test     — run a real yt-dlp probe with the selected
#       cookies+JS runtime and report whether the auth chain works end to
#       end (decryption OK, Premium detected, n-challenge solved).

# Cookie-DB locations yt-dlp knows about. We probe both the legacy and the
# snap-confined Firefox layouts, and the conventional Chromium-family
# Default-profile paths under ~/.config.
_BROWSER_COOKIE_PATHS = {
    "firefox":  [
        "~/.mozilla/firefox",
        "~/snap/firefox/common/.mozilla/firefox",
    ],
    "chrome":   ["~/.config/google-chrome/Default/Cookies"],
    "chromium": ["~/.config/chromium/Default/Cookies"],
    "brave":    ["~/.config/BraveSoftware/Brave-Browser/Default/Cookies"],
    "edge":     ["~/.config/microsoft-edge/Default/Cookies"],
    "opera":    ["~/.config/opera/Cookies"],
    "vivaldi":  ["~/.config/vivaldi/Default/Cookies"],
}


def _browser_cookie_db_exists(browser):
    """True if any of the well-known cookie DB paths for this browser exist
    on disk. For Firefox we look for any profile that has a cookies.sqlite."""
    for raw in _BROWSER_COOKIE_PATHS.get(browser, []):
        p = os.path.expanduser(raw)
        if not os.path.exists(p):
            continue
        if browser == "firefox":
            # any profile under p/ with cookies.sqlite counts
            try:
                for prof in os.listdir(p):
                    if os.path.exists(os.path.join(p, prof, "cookies.sqlite")):
                        return True
            except OSError:
                continue
        else:
            return True
    return False


@app.route("/api/cookies/browsers", methods=["GET"])
def api_cookies_browsers():
    """Enumerate yt-dlp-supported browsers, marking which ones have a cookie
    DB on this host. UI uses this to gray out unavailable choices."""
    return jsonify([
        {"value": name, "label": name.capitalize(),
         "installed": _browser_cookie_db_exists(name)}
        for name in ("firefox", "chrome", "chromium", "brave", "edge", "opera", "vivaldi")
    ])


def _first_youtube_source_url():
    """Pick a sensible URL for the cookie test. Prefer the first YouTube URL
    the user has actually configured — that's the real workload. Otherwise
    fall back to the most-permanent public video on YouTube (jNQXAC9IVRw —
    the first-ever YouTube upload, "Me at the zoo")."""
    try:
        rows = query_db("SELECT url FROM input_sources ORDER BY id")
        for r in rows:
            if is_youtube_url(r["url"]):
                return r["url"]
    except Exception:
        pass
    return "https://www.youtube.com/watch?v=jNQXAC9IVRw"


@app.route("/api/cookies/test", methods=["POST"])
def api_cookies_test():
    """Run the same yt-dlp invocation the recorder would, with --verbose,
    against a known URL. Parse the debug output for the four "good" signals
    (cookies extracted, account cookies found, Premium detected, JS runtime
    available) and return a structured result the UI can display."""
    data = request.get_json(silent=True) or {}
    browser = (data.get("browser") or "").strip()
    cookiefile = (data.get("cookiefile") or "").strip()
    custom_url = (data.get("test_url") or "").strip()
    if not browser and not cookiefile:
        return jsonify({
            "ok": False,
            "error": "Pick a browser or provide a cookies file first",
        })

    # Custom URL wins; otherwise prefer a configured YouTube source; final
    # fallback is the permanent public video.
    if custom_url:
        if not is_youtube_url(custom_url):
            return jsonify({
                "ok": False,
                "error": "Test URL must be a YouTube URL",
            })
        test_url = custom_url
    else:
        test_url = _first_youtube_source_url()

    cmd = [
        "yt-dlp",
        "--no-warnings", "--verbose",
        "--js-runtimes", "node",
        "--skip-download", "--simulate",
        "--extractor-args", "youtube:player_client=tv,mweb,web",
        "--print", "ok format=%(format_id)s height=%(height)s",
        test_url,
    ]
    if browser:
        cmd[1:1] = ["--cookies-from-browser", browser]
    elif cookiefile:
        cmd[1:1] = ["--cookies", cookiefile]

    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=45,
        )
    except subprocess.TimeoutExpired:
        return jsonify({"ok": False, "error": "yt-dlp timed out after 45 s"})
    except FileNotFoundError:
        return jsonify({"ok": False, "error": "yt-dlp not on PATH for the server process"})

    out = (proc.stdout or "") + "\n" + (proc.stderr or "")

    # Parse for the diagnostic markers we care about.
    import re as _re
    cookies_extracted = None
    decryption_errors = 0
    m = _re.search(r"Extracted (\d+) cookies from \S+", out)
    if m:
        cookies_extracted = int(m.group(1))
    m = _re.search(r"\((\d+) could not be decrypted\)", out)
    if m:
        decryption_errors = int(m.group(1))

    found_account = "Found YouTube account cookies" in out
    premium = "Detected YouTube Premium subscription" in out

    js_runtime = None
    m = _re.search(r"JS runtimes: (\S+)", out)
    if m and m.group(1) != "none":
        js_runtime = m.group(1)

    n_challenge_solved = "Solving JS challenges using node" in out or "Solving JS challenges using deno" in out

    resolved_format = None
    m = _re.search(r"^ok format=(\S+) height=(\S+)", out, _re.MULTILINE)
    if m:
        resolved_format = f"{m.group(1)} ({m.group(2)}p)"

    # Surface yt-dlp's last ERROR line if extraction failed, so the user
    # gets the actual reason and not just "ok=False".
    error_msg = None
    if proc.returncode != 0 or not resolved_format:
        err_lines = [l for l in out.splitlines() if l.startswith("ERROR:")]
        error_msg = err_lines[-1] if err_lines else f"yt-dlp exited {proc.returncode} with no resolvable format"

    return jsonify({
        "ok": bool(resolved_format and not error_msg),
        "test_url": test_url,
        "cookies_extracted": cookies_extracted,
        "decryption_errors": decryption_errors,
        "found_account_cookies": found_account,
        "premium": premium,
        "js_runtime": js_runtime,
        "n_challenge_solved": n_challenge_solved,
        "resolved_format": resolved_format,
        "error": error_msg,
    })


@app.route("/api/settings", methods=["GET", "POST"])
def api_settings():
    if request.method == "GET":
        settings = {
            "recording_folder": get_setting("recording_folder"),
            "chunk_duration": get_setting("chunk_duration"),
            "skip_duration": get_setting("skip_duration"),
            "ytdlp_cookies_from_browser": get_setting("ytdlp_cookies_from_browser", ""),
            "ytdlp_cookies_file": get_setting("ytdlp_cookies_file", ""),
        }
        return jsonify(settings)
    if request.method == "POST":
        data = request.get_json()
        set_setting("recording_folder", data["recording_folder"])
        set_setting("chunk_duration", str(data["chunk_duration"]))
        set_setting("skip_duration", str(data["skip_duration"]))
        set_setting("ytdlp_cookies_from_browser", (data.get("ytdlp_cookies_from_browser") or "").strip())
        set_setting("ytdlp_cookies_file", (data.get("ytdlp_cookies_file") or "").strip())

        logger.info(f"⚙️ Settings updated: folder={data['recording_folder']}, skip_duration={data['skip_duration']}, chunk={data['chunk_duration']}s")
        return jsonify({"status": "updated"})

# ------------------- Recordings API and Serving -------------------


def get_video_codec(ts_file_path):
    """Detect video codec of a TS file using ffprobe"""
    try:
        result = subprocess.check_output([
            'ffprobe', '-v', 'error',
            '-select_streams', 'v:0',
            '-show_entries', 'stream=codec_name',
            '-of', 'default=noprint_wrappers=1:nokey=1',
            ts_file_path
        ]).decode().strip()
        return result
    except subprocess.CalledProcessError:
        return None

def needs_transcoding(ts_file_path):
    """Check if file needs transcoding (MPEG-2)"""
    codec = get_video_codec(ts_file_path)
    if codec:
        # Split multiple lines and strip each
        codec_list = [c.strip() for c in codec.splitlines()]
    else:
        codec_list = []

    logger.info(f"Video Codec for file {ts_file_path} = {codec_list}")

    # Return True if any of the codecs is MPEG-2
    return any(c in ['mpeg2video', 'mpeg2'] for c in codec_list)

# To DO
# to improve the playlist generation time, use the duration on the filename itself, but cross verify ffprobe also give same.

def parse_duration_from_filename(ts_file: str):
    # Filename encodes only the start time (HHMMSS), not duration — use ffprobe.
    return None

def get_segment_duration(full_path: Path, ts_file: str, use_filename=True):
    """
    Get duration of a segment file.
    Priority:
      1. Parse from filename (fast)   → if use_filename=True and format matches
      2. Fall back to ffprobe (accurate but slow)
    """
    if use_filename:
        duration = parse_duration_from_filename(ts_file)
        if duration is not None:
            return duration  # Success: fast path!

    # Fallback: use ffprobe
    try:
        result = subprocess.check_output(
            ['ffprobe', '-v', 'error', '-show_entries', 'format=duration',
             '-of', 'default=noprint_wrappers=1:nokey=1', str(full_path)],
            stderr=subprocess.DEVNULL
        ).decode().strip()
        if result:
            return float(result)
    except Exception as e:
        logger.warning(f"ffprobe failed for {ts_file}: {e}")

    # Final fallback: assume 10 seconds (common for HLS)
    logger.warning(f"Could not determine duration for {ts_file}, assuming 10s")
    return 10.0

def generate_m3u8(date_folder_path, files, output_m3u8, thumbnail_path,rec_session_id):
    start_time = time.time()

    # Sort files by timestamp in filename (HHMMSS.mp4)
    def extract_time(f):
        try:
            return datetime.strptime(f.replace(SEGMENT_EXT, ''), SEGMENT_TIME_FMT)
        except Exception:
            return datetime.min

    files = sorted(files, key=extract_time)

    from_time = None
    to_time = None
    transcode = False
    

    if files:
        try:
            first_time = extract_time(files[0])
            last_time = extract_time(files[-1])
            from_time = first_time.strftime('%H:%M:%S')
            to_time = last_time.strftime('%H:%M:%S')
        except Exception as e:
            logger.warning(f"Failed to parse from/to time for session {rec_session_id}: {e}")

        # Check first file for codec info
        first_ts_path = os.path.join(date_folder_path, files[0])
        if os.path.exists(first_ts_path):
            try:
                transcode = needs_transcoding(first_ts_path)
                logger.info(f"Session {rec_session_id}: Transcode needed = {transcode}")
            except Exception as e:
                logger.error(f"Error checking codec for {first_ts_path}: {e}")
                transcode = False

    # === Generate thumbnail from first file ===
   
    ''' if not os.path.exists(thumbnail_path) and files:
        first_ts_path = os.path.join(date_folder_path, files[0])
        try:
            subprocess.run([
                'ffmpeg', '-i', first_ts_path,
                '-ss', '00:00:01', '-vframes', '1',
                '-q:v', '2', '-y', thumbnail_path
            ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            logger.info(f"Generated thumbnail: {thumbnail_path}")
        except subprocess.CalledProcessError:
            logger.error(f"Failed to generate thumbnail for session {rec_session_id}")
    '''
    route_prefix = "/recordings_rout"

    max_duration = 1.0
    segment_lines = []
    recording_folder = get_setting("recording_folder", "/mnt/RECORD")
    recording_root = Path(recording_folder)
  
    # === Generate the M3U8 playlist ===
    with open(output_m3u8, 'w') as m3u8:
      
        for ts_file in files:
            #rel_path = (Path(date_folder_path) / ts_file).relative_to(recording_root)
            full_path = Path(date_folder_path) / ts_file
            rel_path = full_path.relative_to(recording_root)
            segment_url = f"/recordings_rout/{rel_path.as_posix()}"
            try:
                duration = get_segment_duration(full_path, ts_file, use_filename=False)
                if duration > max_duration:
                    max_duration = duration
                
                segment_lines.append(f'#EXTINF:{duration:.3f},\n{segment_url}\n')
            except Exception as e:
                logger.error(f"Error processing {ts_file}: {e}")
                continue

        target_duration = math.ceil(max_duration)            
        # ✅ Write headers AFTER knowing target duration
        m3u8.write('#EXTM3U\n')
        m3u8.write('#EXT-X-VERSION:3\n')
        m3u8.write(f'#EXT-X-TARGETDURATION:{target_duration}\n')
        m3u8.write('#EXT-X-MEDIA-SEQUENCE:0\n')
        m3u8.write('#EXT-X-PLAYLIST-TYPE:VOD\n')

																																																																																																																																																																																																																																																																																																																																						
        # Write segments
        for line in segment_lines:
            m3u8.write(line)

        m3u8.write('#EXT-X-ENDLIST\n')

    elapsed = time.time() - start_time
    logger.info(f"Generated {output_m3u8} in {elapsed:.2f} seconds")

   
    return from_time, to_time, transcode

@app.route("/recordings_rout/<path:filename>")
def serve_recording(filename):
    # Security
    if ".." in filename:
        return "Invalid path", 400

    project_root = Path.cwd()
    recording_root = Path(get_setting("recording_folder", "/mnt/recordings"))

    def _serve(parent, name):
        response = send_from_directory(parent, name)
        # Playlists update continuously for live/event streams — Flask's default
        # 12h max-age would freeze the player on the initial snapshot. Force
        # revalidation on every request.
        if filename.endswith(".m3u8"):
            response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
            response.headers["Pragma"] = "no-cache"
            response.headers["Expires"] = "0"
        return response

    # 1️⃣ If playlist / temp file → project directory
    project_path = project_root / filename
    if project_path.exists():
        return _serve(project_path.parent, project_path.name)

    # 2️⃣ Else → real recordings folder
    recording_path = recording_root / filename
    if not recording_path.exists():
        logger.warning(f"Recording not found: {filename}")
        return "File not found", 404

    # 3️⃣ MPEG-2 MP4 files cannot be decoded by browsers — transcode on-the-fly.
    if filename.endswith(".mp4"):
        codec = _get_source_codec_for_path(filename)
        if codec == 'mpeg2video':
            logger.info(f"Transcoding MPEG-2 → H.264 for playback: {filename}")
            return transcode_mp4_and_stream(str(recording_path))

    return _serve(recording_path.parent, recording_path.name)


def serve_transcoded_playlist(full_path, filename):
    """Modify m3u8 playlist to add transcode parameter to segment files"""
    with open(full_path, 'r') as f:
        content = f.read()

    dir_path = os.path.dirname(filename)

    lines = content.split('\n')
    modified_lines = []

    for line in lines:
        if line.strip().endswith(SEGMENT_EXT):
            modified_lines.append(f"{line}?transcode=true")
        else:
            modified_lines.append(line)
    
    return '\n'.join(modified_lines), 200, {
        'Content-Type': 'application/vnd.apple.mpegurl',
        'Cache-Control': 'no-cache'
    }

def transcode_and_stream(ts_file_path):
    """Transcode MPEG-2 to H.264 on-the-fly and stream"""
    logging.info(f"Transcoding and streaming file -------{ts_file_path}")
    def generate():
        process = subprocess.Popen([
            'ffmpeg',
            '-i', ts_file_path,
            '-c:v', 'libx264',
            '-preset', 'ultrafast',
            '-crf', '23',
            '-c:a', 'aac',
            '-b:a', '128k',
            '-f', 'mpegts',
            '-'
        ], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        
        try:
            while True:
                chunk = process.stdout.read(8192)
                if not chunk:
                    break
                yield chunk
        finally:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
    
    return app.response_class(
        generate(),
        mimetype='video/mp2t',
        headers={
            'Cache-Control': 'no-cache',
            'Content-Type': 'video/mp2t'
        }
    )

def _has_moov_at_front(file_path):
    """Return True if the MP4 file has a moov atom before its mdat (faststart layout)."""
    import struct
    try:
        with open(file_path, 'rb') as f:
            while True:
                header = f.read(8)
                if len(header) < 8:
                    return False
                box_size = struct.unpack('>I', header[:4])[0]
                box_type = header[4:8]
                if box_type == b'moov':
                    return True
                if box_type in (b'mdat', b'moof'):
                    return False  # hit data before moov
                if box_size < 8:
                    return False
                f.seek(box_size - 8, 1)
    except Exception:
        return False


def _has_moov_anywhere(file_path):
    """Return True if a moov box exists anywhere in the file (file is a valid playable MP4)."""
    import struct
    try:
        with open(file_path, 'rb') as f:
            while True:
                header = f.read(8)
                if len(header) < 8:
                    return False
                box_size = struct.unpack('>I', header[:4])[0]
                box_type = header[4:8]
                if box_type == b'moov':
                    return True
                if box_size < 8:
                    return False
                f.seek(box_size - 8, 1)
    except Exception:
        return False


def _write_nomoov_marker(file_path):
    """Create a sidecar <file>.nomoov marker so corrupt status survives restarts."""
    try:
        with open(file_path + ".nomoov", "w"):
            pass
    except OSError:
        pass


def _remove_nomoov_marker(file_path):
    try:
        os.remove(file_path + ".nomoov")
    except OSError:
        pass


def _faststart_one(file_path):
    """Remux one completed MP4 segment to moov-at-front (faststart) in-place."""
    tmp = file_path + ".fstmp"
    try:
        r = subprocess.run(
            ['ffmpeg', '-y', '-i', file_path,
             '-c', 'copy', '-movflags', '+faststart', tmp],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=600
        )
        if r.returncode == 0:
            os.replace(tmp, file_path)
            _faststart_skip.discard(file_path)
            _remove_nomoov_marker(file_path)
            logger.debug(f"[faststart] converted {file_path}")
        else:
            # Conversion failed — add to skip set so we don't retry every cycle.
            # Do NOT write .nomoov here: the file may have moov-at-end and be
            # perfectly playable. .nomoov is only for genuinely moov-less files.
            _faststart_skip.add(file_path)
            logger.warning(f"[faststart] ffmpeg failed for {file_path}")
            if os.path.exists(tmp):
                os.remove(tmp)
    except Exception as e:
        _faststart_skip.add(file_path)
        logger.warning(f"[faststart] error processing {file_path}: {e}")
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def _faststart_worker():
    """Background thread: convert completed hourly segments to faststart layout.

    Runs every 3 minutes.  For each closed (non-current-hour) HHMM.mp4 that
    has moov at the end, runs `ffmpeg -c copy -movflags +faststart` in-place.
    Files actively being written by ffmpeg are skipped.
    """
    import struct
    while True:
        try:
            time.sleep(180)
            recording_folder = get_setting("recording_folder", "/mnt/RECORD")
            if not os.path.isdir(recording_folder):
                continue

            today_str = datetime.now().strftime("%Y%m%d")

            # Source folders that have an active recording (output_dir = source folder)
            with recording_lock:
                active_dirs = {info['output_dir'] for info in active_recordings.values()}

            for source_dir in Path(recording_folder).iterdir():
                if not source_dir.is_dir():
                    continue
                for date_dir in source_dir.iterdir():
                    if not date_dir.is_dir():
                        continue
                    try:
                        datetime.strptime(date_dir.name, "%Y%m%d")
                    except ValueError:
                        continue

                    # For an active source's today folder, the currently-written
                    # segment is the lexicographically last HHMM.mp4 — ffmpeg
                    # always opens new segments in forward time order.
                    live_name = None
                    if date_dir.name == today_str and str(source_dir) in active_dirs:
                        seg_names = sorted(
                            f.name for f in date_dir.glob("*.mp4")
                            if SEGMENT_RE.match(f.name)
                        )
                        live_name = seg_names[-1] if seg_names else None

                    for mp4_file in sorted(date_dir.glob("*.mp4")):
                        m = SEGMENT_RE.match(mp4_file.name)
                        if not m:
                            continue
                        if mp4_file.name == live_name:
                            continue
                        fp = str(mp4_file)
                        if _has_moov_at_front(fp):
                            # Already faststart — remove any stale .nomoov marker
                            # that may have been left by an older version of this code.
                            _remove_nomoov_marker(fp)
                            continue
                        if not _has_moov_anywhere(fp):
                            # Genuinely corrupt: no moov atom — mark once and skip forever.
                            _write_nomoov_marker(fp)
                            _faststart_skip.add(fp)
                            continue
                        # moov exists but is at the end — valid playable file.
                        # Try to convert to faststart; on failure just skip (still playable).
                        if fp in _faststart_skip:
                            continue
                        _faststart_one(fp)
        except Exception as e:
            logger.error(f"[faststart_worker] unexpected error: {e}")


def transcode_mp4_and_stream(mp4_file_path):
    """Transcode an MPEG-2 MP4 to H.264 fragmented MP4 on-the-fly for browser playback."""
    def generate():
        process = subprocess.Popen([
            'ffmpeg', '-i', mp4_file_path,
            '-c:v', 'libx264', '-preset', 'ultrafast', '-crf', '23',
            '-c:a', 'aac', '-b:a', '128k',
            '-movflags', 'frag_keyframe+empty_moov+default_base_moof',
            '-f', 'mp4', '-'
        ], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        try:
            while True:
                chunk = process.stdout.read(65536)
                if not chunk:
                    break
                yield chunk
        finally:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()

    return Response(generate(), mimetype='video/mp4',
                    headers={'Cache-Control': 'no-cache'})

def _get_source_codec_for_path(filename):
    """Return the primary video codec for a recording URL path.

    filename is the tail after /recordings_rout/, e.g.
    '<record_folder_name>/<YYYYMMDD>/<HHMM>.mp4'.  The first path component
    is the record_folder_name stored in input_sources.

    The DB value may contain multiple newline-separated codec names (one per
    video PID detected by ffprobe).  Returns the first non-empty one.
    """
    parts = filename.split('/')
    if not parts:
        return None
    source_folder = parts[0]
    row = query_db(
        "SELECT codec FROM input_sources WHERE record_folder_name=?",
        [source_folder], one=True
    )
    if not row or not row['codec']:
        return None
    # codec may be 'mpeg2video\nmpeg2video' — take the first non-empty line
    for line in row['codec'].splitlines():
        line = line.strip()
        if line:
            return line
    return None

def _probe_segment_duration(file_path):
    """ffprobe a segment's container duration. Returns float seconds, or None
    on failure. Cheap (~50 ms) for fragmented MP4."""
    try:
        result = subprocess.check_output(
            ['ffprobe', '-v', 'error',
             '-show_entries', 'format=duration',
             '-of', 'default=noprint_wrappers=1:nokey=1',
             file_path],
            stderr=subprocess.DEVNULL, timeout=5
        ).decode().strip()
        return float(result) if result else None
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, ValueError, OSError):
        return None


# ---- Per-hour metadata (HH00.hour.json) -----------------------------------
# Authoritative source-of-truth for the hour-slot timeline. Each recording
# hour gets one JSON file listing all parts (the live head HH00.mp4 + any
# earlier HH00_p<N>.mp4 part files from crash-restarts), each with its
# stamped actual_start and ffprobe duration. The slot/recordings API reads
# this to build the merged-interval + gap timeline that the player renders.
# Older recordings (no hour.json yet) fall through to the legacy scan-by-file
# path so historical browsing keeps working.

_hour_meta_lock = threading.Lock()


def _hour_meta_path(date_folder, hour):
    return os.path.join(date_folder, f"{int(hour):02d}00.hour.json")


def _read_hour_meta(date_folder, hour):
    path = _hour_meta_path(date_folder, hour)
    if not os.path.exists(path):
        return {}
    try:
        with open(path) as fh:
            return json.load(fh) or {}
    except (OSError, ValueError, json.JSONDecodeError):
        return {}


def _write_hour_meta(date_folder, hour, data):
    path = _hour_meta_path(date_folder, hour)
    data["updated_at"] = time.time()
    tmp = path + ".tmp"
    try:
        with open(tmp, "w") as fh:
            json.dump(data, fh)
        os.replace(tmp, path)
    except OSError as exc:
        logger.warning(f"[HOUR-META] write {path} failed: {exc}")


def _ensure_hour_meta_struct(date_folder, hour):
    data = _read_hour_meta(date_folder, hour)
    if not data:
        data = {
            "hour": int(hour),
            "hour_start_sec_in_day": int(hour) * 3600,
            "parts": [],
        }
    data.setdefault("parts", [])
    return data


def _append_hour_part(date_folder, hour, file_basename, ended_reason="live"):
    """Idempotently add a part entry. No-op if one already exists for this
    file. actual_start/duration are left null — the stamper fills them in
    once the file is on disk and stable."""
    with _hour_meta_lock:
        data = _ensure_hour_meta_struct(date_folder, hour)
        for p in data["parts"]:
            if p.get("file") == file_basename:
                return
        data["parts"].append({
            "file": file_basename,
            "actual_start_unix": None,
            "actual_start_sec_in_day": None,
            "duration_sec": None,
            "ended_reason": ended_reason,
        })
        _write_hour_meta(date_folder, hour, data)


def _update_hour_part(date_folder, hour, file_basename, **updates):
    """Patch fields on a specific part entry. Creates the entry if missing
    (covers files that pre-date the hour.json convention or the rare race
    where the stamper sees the file before _start_recording_inner appended
    it)."""
    if not updates:
        return
    with _hour_meta_lock:
        data = _ensure_hour_meta_struct(date_folder, hour)
        for p in data["parts"]:
            if p.get("file") == file_basename:
                p.update(updates)
                _write_hour_meta(date_folder, hour, data)
                return
        entry = {
            "file": file_basename,
            "actual_start_unix": None,
            "actual_start_sec_in_day": None,
            "duration_sec": None,
            "ended_reason": "live",
        }
        entry.update(updates)
        data["parts"].append(entry)
        _write_hour_meta(date_folder, hour, data)


def _rename_head_to_part(date_folder, hour):
    """If <date>/HH00.mp4 exists from a previous run, rename it to the next
    free HH00_p<N>.mp4 (and rename its sidecar). Patches the hour.json entry
    to point to the new filename and flips ended_reason: "live" → "crash"
    (any reopen mid-hour means ffmpeg didn't cleanly close — clean exits
    only happen on the hour boundary, where ffmpeg opens a NEW HH00 file
    in the next hour, not the same one). Returns the new basename or None."""
    head_name = f"{int(hour):02d}00.mp4"
    head_path = os.path.join(date_folder, head_name)
    if not os.path.exists(head_path):
        return None
    n = 1
    while os.path.exists(os.path.join(date_folder, f"{int(hour):02d}00_p{n}.mp4")):
        n += 1
    new_name = f"{int(hour):02d}00_p{n}.mp4"
    new_path = os.path.join(date_folder, new_name)
    try:
        os.rename(head_path, new_path)
    except OSError as exc:
        logger.warning(f"[HOUR-META] rename {head_path} → {new_path} failed: {exc}")
        return None
    old_sidecar = head_path + ".meta.json"
    if os.path.exists(old_sidecar):
        try:
            os.rename(old_sidecar, new_path + ".meta.json")
        except OSError:
            pass
    nomoov = head_path + ".nomoov"
    if os.path.exists(nomoov):
        try:
            os.rename(nomoov, new_path + ".nomoov")
        except OSError:
            pass
    with _hour_meta_lock:
        data = _ensure_hour_meta_struct(date_folder, hour)
        patched = False
        for p in data["parts"]:
            if p.get("file") == head_name:
                p["file"] = new_name
                if p.get("ended_reason") == "live":
                    p["ended_reason"] = "crash"
                patched = True
                break
        if not patched:
            data["parts"].append({
                "file": new_name,
                "actual_start_unix": None,
                "actual_start_sec_in_day": None,
                "duration_sec": None,
                "ended_reason": "crash",
            })
        _write_hour_meta(date_folder, hour, data)
    logger.info(f"[HOUR-META] Renamed crash head {head_name} → {new_name}")
    return new_name


def _read_segment_meta(file_path):
    """Read the sidecar JSON for `file_path`. Returns {} on missing/corrupt.
    The sidecar holds duration_sec / mtime_at_probe (written by the duration
    cache) and actual_start_unix / actual_start_sec_in_day / actual_start_hhmmss
    (written once by the stamper thread at file creation)."""
    sidecar = file_path + ".meta.json"
    if not os.path.exists(sidecar):
        return {}
    try:
        with open(sidecar) as fh:
            return json.load(fh) or {}
    except (OSError, ValueError, json.JSONDecodeError):
        return {}


def _write_segment_meta(file_path, updates):
    """Merge `updates` into the sidecar JSON and atomically replace.
    Preserves any existing keys not present in `updates` — critical because
    the stamper thread and the duration cache both write to the same file
    and must not clobber each other's fields."""
    sidecar = file_path + ".meta.json"
    existing = _read_segment_meta(file_path)
    existing.update(updates)
    try:
        tmp = sidecar + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(existing, fh)
        os.replace(tmp, sidecar)
    except OSError:
        pass


def _get_segment_duration_cached(file_path):
    """Cached wrapper around _probe_segment_duration. Sidecar JSON
    <file>.meta.json holds {duration_sec, mtime_at_probe}. The cache is
    invalidated when the file's mtime advances past the stored mtime —
    that's how live/still-growing files get re-probed each call while
    completed files probe at most once.

    Returns float seconds or None."""
    try:
        cur_mtime = os.path.getmtime(file_path)
    except OSError:
        return None
    meta = _read_segment_meta(file_path)
    if abs(meta.get("mtime_at_probe", 0) - cur_mtime) < 0.5:
        d = meta.get("duration_sec")
        if isinstance(d, (int, float)):
            return float(d)
    duration = _probe_segment_duration(file_path)
    if duration is not None:
        _write_segment_meta(file_path, {
            "duration_sec": duration,
            "mtime_at_probe": cur_mtime,
            "probed_at": time.time(),
        })
    return duration


def _get_segment_actual_start_sec(file_path, filename_start_sec, eff_end):
    """Return the file's actual first-content second-in-day. Strategy:
      1. Prefer the stamped sidecar value (sub-second accurate, written at
         file creation by the actual_start stamper thread). This catches
         the "filename says 22:44 but content starts at 22:45 because of
         pre-roll" case the user reported.
      2. Fall back to (mtime − ffprobe_duration), which is accurate for
         closed files but lossy for the live (still-growing) file.
      3. Last resort: filename_start_sec.
    Clamped to [filename_start_sec, eff_end] in all branches — a file can't
    legitimately start earlier than its filename or later than it ends."""
    meta = _read_segment_meta(file_path)
    stamped = meta.get("actual_start_sec_in_day")
    if isinstance(stamped, (int, float)):
        return max(filename_start_sec, min(int(stamped), eff_end))
    duration = _get_segment_duration_cached(file_path)
    if duration is not None and duration > 0:
        derived = max(filename_start_sec, eff_end - duration)
        return min(derived, eff_end)
    return filename_start_sec


# ---- Actual-start stamper -------------------------------------------------
# Single daemon thread that polls every 0.5 s for newly-created HHMM.mp4
# files in any active recording's date folder, and stamps each with the
# wall-clock moment it first observed the file. That moment is, within ±0.5 s,
# when ffmpeg's segment muxer wrote the first packet to that segment — the
# authoritative "actual recording start" we want for the playbar.
#
# Without this, slot/recordings APIs back-compute actual_start as
# (mtime − duration). That's accurate for closed files but unstable for the
# live (still-growing) file (mtime and duration race each other), and it
# can't capture the case where ffmpeg opened a file at 22:44:30 (pre-roll)
# but the first network packet arrived at 22:45:00 — the watcher catches that
# distinction; mtime-duration math doesn't.
_stamper_started = False
_stamper_lock = threading.Lock()


def _stamp_actual_start_for_file(file_path, freshness_sec=5.0):
    """Idempotently write actual_start_* into the file's sidecar. Skips if:
      (a) sidecar already contains actual_start_unix (write-once semantics), or
      (b) file mtime is older than freshness_sec (treat as not-newly-created;
          avoids stamping pre-existing files with NOW after app restart)."""
    try:
        st = os.stat(file_path)
    except OSError:
        return
    if (time.time() - st.st_mtime) > freshness_sec:
        return
    meta = _read_segment_meta(file_path)
    if "actual_start_unix" in meta:
        return
    now = time.time()
    dt = datetime.fromtimestamp(now)
    _write_segment_meta(file_path, {
        "actual_start_unix": now,
        "actual_start_sec_in_day": dt.hour * 3600 + dt.minute * 60 + dt.second,
        "actual_start_hhmmss": dt.strftime("%H:%M:%S"),
    })


def _maintain_hour_meta_for_folder(date_dir):
    """Walk a date folder once and refresh HH00.hour.json for every hour
    that has at least one segment file on disk. Idempotent — each call is
    cheap (sidecar reads cached, ffprobe results cached via _get_segment_*).

    Fields populated from the per-file sidecar:
      • actual_start_unix / actual_start_sec_in_day  (stamped on creation)
      • duration_sec  (ffprobe cache; live head approximated from mtime)

    ended_reason transitions:
      • "live" → "rollover" once the hour is no longer the current clock
        hour AND a later hour's file exists (clean rotation by ffmpeg).
      • "live" → "stopped" once the hour is no longer the current clock
        hour AND no later file exists (recording ended cleanly within the
        hour). "crash" entries are set at rename time and never auto-changed.
    """
    try:
        entries = os.listdir(date_dir)
    except OSError:
        return

    by_hour = defaultdict(list)
    for fname in entries:
        m = SEGMENT_RE.match(fname)
        if not m:
            continue
        try:
            hour = int(m.group(1)[:2])
        except ValueError:
            continue
        by_hour[hour].append(fname)
    if not by_hour:
        return

    now_ts = time.time()
    today_str = datetime.now().strftime("%Y%m%d")
    folder_is_today = os.path.basename(date_dir.rstrip("/")) == today_str
    cur_hour = datetime.now().hour if folder_is_today else None

    for hour in sorted(by_hour.keys()):
        for fname in by_hour[hour]:
            file_path = os.path.join(date_dir, fname)
            try:
                st = os.stat(file_path)
            except OSError:
                continue
            updates = {}
            sc = _read_segment_meta(file_path)
            asu = sc.get("actual_start_unix")
            ass = sc.get("actual_start_sec_in_day")
            if asu is not None:
                updates["actual_start_unix"] = asu
            if ass is not None:
                updates["actual_start_sec_in_day"] = ass
            age = now_ts - st.st_mtime
            if age > 5.0:
                duration = _get_segment_duration_cached(file_path)
                if duration is not None:
                    updates["duration_sec"] = duration
            elif asu is not None:
                # Live head — duration is mtime − start, no ffprobe needed.
                updates["duration_sec"] = max(0.0, st.st_mtime - asu)
            if updates:
                _update_hour_part(date_dir, hour, fname, **updates)

    # ended_reason transitions for previous hours' live entries.
    if cur_hour is not None:
        sorted_hours = sorted(by_hour.keys())
        max_hour_on_disk = sorted_hours[-1]
        for hour in sorted_hours:
            if hour >= cur_hour:
                continue
            data = _read_hour_meta(date_dir, hour)
            parts = data.get("parts", [])
            if not parts:
                continue
            mutated = False
            for p in parts:
                if p.get("ended_reason") != "live":
                    continue
                fname = p.get("file")
                if not fname:
                    continue
                file_path = os.path.join(date_dir, fname)
                try:
                    age = now_ts - os.path.getmtime(file_path)
                except OSError:
                    continue
                if age > 30:
                    p["ended_reason"] = "rollover" if max_hour_on_disk > hour else "stopped"
                    mutated = True
            if mutated:
                _write_hour_meta(date_dir, hour, data)


def _actual_start_stamper_loop():
    while True:
        try:
            with recording_lock:
                snapshot = [(sid, info.get("output_dir"))
                            for sid, info in active_recordings.items()
                            if info.get("output_dir")]
            today_folder = datetime.now().strftime("%Y%m%d")
            for _sid, output_dir in snapshot:
                date_dir = os.path.join(output_dir, today_folder)
                if not os.path.isdir(date_dir):
                    continue
                try:
                    entries = os.listdir(date_dir)
                except OSError:
                    continue
                for fname in entries:
                    if SEGMENT_RE.match(fname):
                        _stamp_actual_start_for_file(os.path.join(date_dir, fname))
                _maintain_hour_meta_for_folder(date_dir)
        except Exception as e:
            logger.debug(f"[STAMP] loop error: {e}")
        time.sleep(0.5)


def start_actual_start_stamper():
    """Idempotent. Spawns the daemon thread at most once per process."""
    global _stamper_started
    with _stamper_lock:
        if _stamper_started:
            return
        _stamper_started = True
    threading.Thread(target=_actual_start_stamper_loop,
                     name="actual_start_stamper",
                     daemon=True).start()
    logger.info("[STAMP] actual-start stamper thread started")


def _gap_reason_label(ended_reason: str) -> str:
    """Human-readable reason why a recording gap occurred, derived from the
    ended_reason field stored in the hour.json part metadata."""
    if ended_reason == "crash":
        return "Stream interrupted (crash / stall restart)"
    if ended_reason == "live":
        # File was still "live" when the gap started — the app process died
        # without a clean shutdown (power cut, OOM kill, force-restart).
        return "App restarted or shut down unexpectedly"
    if ended_reason == "stopped":
        return "Recording was stopped"
    if ended_reason == "rollover":
        return "Hour boundary"
    return "Unknown"


@app.route("/api/recording_slots", methods=["GET"])
def api_recording_slots():
    """One slot per clock-hour. Restart-within-hour files collapse into the
    same slot; the gaps between them are reported as 'missing' time so the UI
    can show interruptions.

    A file's interval is computed as (mtime - ffprobe_duration, mtime) rather
    than (filename_start, mtime). This catches the 'ghost gap' case where the
    filename says 14:00 but ffmpeg actually started writing at 14:00:30 due
    to restart/probe latency — back-computing from duration surfaces the 30 s
    as a real missing slice. -reset_timestamps 1 zeros out ffprobe's
    start_time, so duration is the only honest signal."""
    logging.info("=== /api/recording_slots called ===")

    recording_folder = get_setting("recording_folder", "/mnt/RECORD")
    source_filter = request.args.get("source")
    date_filter = request.args.get("date")

    if not source_filter or not date_filter:
        return jsonify({"error": "Missing source or date"}), 400

    folder_date = _to_folder_date(date_filter)
    date_folder = os.path.join(recording_folder, source_filter, folder_date)
    if not os.path.exists(date_folder):
        return jsonify({"error": "Date folder not found"}), 404

    all_segment_files = [f for f in os.listdir(date_folder) if f.endswith(SEGMENT_EXT)]
    if not all_segment_files:
        return jsonify([])

    # Collect hour-buckets that contain at least one file with a .nomoov marker
    # (written by _faststart_one when ffmpeg can't read the file — no moov atom).
    corrupt_hours = set()
    for f in all_segment_files:
        m = SEGMENT_RE.match(f)
        if not m:
            continue
        if os.path.exists(os.path.join(date_folder, f + ".nomoov")):
            try:
                t = datetime.strptime(m.group(1), SEGMENT_TIME_FMT)
                fs = t.hour * 3600 + t.minute * 60 + t.second
                corrupt_hours.add(fs // 3600)
            except ValueError:
                pass

    HOUR_SECS = 3600
    now = datetime.now()
    is_today = (now.strftime("%Y%m%d") == folder_date)
    now_sec_in_day = now.hour * 3600 + now.minute * 60 + now.second

    # Build (actual_start_sec, eff_end) per file. Strategy:
    #   1. Prefer HH00.hour.json: actual_start_sec_in_day + duration_sec are
    #      maintained by the stamper for every part file. This is the
    #      authoritative source for hour-bucketed recordings (HH00.mp4 +
    #      HH00_p<N>.mp4 parts).
    #   2. Fall back to legacy per-file inference: eff_end = mtime, actual_start
    #      = eff_end − ffprobe_duration. Used when hour.json hasn't been
    #      written yet, or for older recordings predating this convention.
    file_intervals = []
    hour_meta_by_hour = {}
    for f in all_segment_files:
        m = SEGMENT_RE.match(f)
        if not m:
            continue
        try:
            hhmm = m.group(1)
            hour = int(hhmm[:2])
            minute = int(hhmm[2:])
        except ValueError:
            continue
        filename_start_sec = hour * 3600 + minute * 60
        next_hour = (hour + 1) * 3600

        if hour not in hour_meta_by_hour:
            hm = _read_hour_meta(date_folder, hour)
            hour_meta_by_hour[hour] = {p.get("file"): p for p in hm.get("parts", [])}
        meta_entry = hour_meta_by_hour[hour].get(f) or {}

        file_path = os.path.join(date_folder, f)
        try:
            mtime_dt = datetime.fromtimestamp(os.path.getmtime(file_path))
            if mtime_dt.strftime("%Y%m%d") == folder_date:
                mtime_sec = mtime_dt.hour * 3600 + mtime_dt.minute * 60 + mtime_dt.second
            else:
                mtime_sec = next_hour  # file rolled into next day
        except OSError:
            mtime_sec = next_hour

        eff_end = max(filename_start_sec, min(mtime_sec, next_hour))

        if isinstance(meta_entry.get("actual_start_sec_in_day"), (int, float)):
            actual_start = max(filename_start_sec,
                               min(int(meta_entry["actual_start_sec_in_day"]), eff_end))
            dur = meta_entry.get("duration_sec")
            if isinstance(dur, (int, float)) and dur > 0:
                meta_end = min(actual_start + int(dur), next_hour)
                # For a crashed/rollover/stopped part, the duration is final —
                # clamp eff_end to it so a stale (newer) mtime doesn't pad the
                # interval and hide the gap that follows. For a live part the
                # opposite is true: the file is still growing and the meta's
                # duration may lag mtime, so prefer the larger value.
                if meta_entry.get("ended_reason") == "live":
                    eff_end = max(eff_end, meta_end)
                else:
                    eff_end = min(eff_end, meta_end)
        else:
            actual_start = _get_segment_actual_start_sec(
                file_path, filename_start_sec, eff_end
            )

        # Part rank: a live head HH00.mp4 has no _pN suffix → rank (1, 0) so
        # it sorts AFTER all part files (rank (0, N)) within the same hour.
        # Crucial for the live-extension block below, which assumes [-1] is
        # the currently-recording file.
        part_n = m.group(2)
        part_rank = (0, int(part_n)) if part_n is not None else (1, 0)
        ended_reason = meta_entry.get("ended_reason", "unknown")
        file_intervals.append((actual_start, eff_end, filename_start_sec, part_rank, f, ended_reason))

    if not file_intervals:
        return jsonify([])

    # Sort by (clock-hour, part_rank) so the live HH00.mp4 head is always
    # the LAST entry within its hour. The live-extension block below relies
    # on file_intervals[-1] being the currently-recording file — without
    # this, lex-order puts "1300.mp4" before "1300_p1.mp4" and the older
    # part gets stretched to "now", hiding the crash gap from the playbar.
    file_intervals.sort(key=lambda x: (x[2], x[3]))

    live_filename_start = None
    if is_today:
        latest_filename_start = file_intervals[-1][2]
        # The last entry is the live head by virtue of the part_rank sort
        # above; just confirm it actually exists on disk and is fresh.
        last_name = file_intervals[-1][4]
        if _is_file_live(os.path.join(date_folder, last_name)):
            live_filename_start = latest_filename_start

        if live_filename_start is not None:
            last_actual_start, last_end, last_filename_start, last_rank, last_name, last_reason = file_intervals[-1]
            live_end = min(now_sec_in_day, ((last_filename_start // HOUR_SECS) + 1) * HOUR_SECS)
            if live_end > last_end:
                file_intervals[-1] = (last_actual_start, live_end, last_filename_start, last_rank, last_name, last_reason)

    # Group by clock-hour. Each entry is (actual_start, eff_end, ended_reason).
    # ended_reason travels with each interval so gap boundaries can be labelled.
    hour_groups = defaultdict(list)
    for actual_start, eff_end, filename_start_sec, _rank, _name, ended_reason in file_intervals:
        hour_groups[filename_start_sec // HOUR_SECS].append((actual_start, eff_end, ended_reason))

    # Anything ≥1s is reported as a real interruption.
    MIN_GAP_SEC = 1
    result = []

    for hour in sorted(hour_groups.keys()):
        intervals = sorted(hour_groups[hour])

        # Merge overlapping/touching intervals within the hour.
        # Each merged entry is [start, end, ended_reason_of_last_contributor].
        merged = [list(intervals[0])]
        for s, e, r in intervals[1:]:
            ps, pe, _ = merged[-1]
            if s <= pe:
                if e > pe:
                    merged[-1][1] = e
                    merged[-1][2] = r  # reason of the later (extending) part
            else:
                merged.append([s, e, r])

        slot_from = merged[0][0]
        slot_to = merged[-1][1]

        gaps = []
        for i in range(len(merged) - 1):
            gap_start = merged[i][1]
            gap_end = merged[i + 1][0]
            if gap_end - gap_start >= MIN_GAP_SEC:
                gaps.append({
                    "from_sec": gap_start,
                    "to_sec": gap_end,
                    "reason": _gap_reason_label(merged[i][2]),
                })

        recorded_sec = sum(e - s for s, e, _ in merged)
        missing_sec = max(0, (slot_to - slot_from) - recorded_sec)

        is_live = (live_filename_start is not None and
                   live_filename_start // HOUR_SECS == hour)

        result.append({
            "from_sec": slot_from,
            "to_sec": slot_to,
            "source": source_filter,
            "date": date_filter,
            "gaps": gaps,
            "recorded_sec": recorded_sec,
            "missing_sec": missing_sec,
            "is_live": is_live,
            "has_corrupt": hour in corrupt_hours,
        })

    logging.info(f"Generated {len(result)} hourly slot(s) for {source_filter} {date_filter}")
    return jsonify(result)

@app.route("/api/recording_dates", methods=["GET"])
def api_recording_dates():
    """Return dates (YYYY-MM-DD) that have recordings for a given source folder."""
    recording_folder = get_setting("recording_folder", "RECORD")
    source = request.args.get("source")
    if not source:
        return jsonify({"error": "Missing source"}), 400
    source_folder = os.path.join(recording_folder, source)
    if not os.path.isdir(source_folder):
        return jsonify([])
    dates = []
    try:
        for d in os.listdir(source_folder):
            date_path = os.path.join(source_folder, d)
            if os.path.isdir(date_path):
                if any(f.endswith(SEGMENT_EXT) for f in os.listdir(date_path)):
                    dates.append(_from_folder_date(d))
    except OSError:
        pass
    dates.sort(reverse=True)  # most recent first
    return jsonify(dates)


def _kill_session_live_processes(session_id):
    if not session_id:
        return
    with _live_hls_lock:
        procs = _live_hls_processes.pop(session_id, [])
    for p in procs:
        try:
            p.terminate()
        except Exception:
            pass


def _kill_all_live_processes():
    """Kill every tracked live-stream process (called on startup and shutdown)."""
    with _live_hls_lock:
        all_procs = [p for procs in _live_hls_processes.values() for p in procs]
        _live_hls_processes.clear()
    for p in all_procs:
        try:
            p.terminate()
        except Exception:
            pass
    if all_procs:
        logger.info("[STARTUP] Killed %d leftover live-stream processes", len(all_procs))


def _live_process_reaper():
    """Background thread: kill any live-stream process that exited or has been
    running for more than 2 hours (browser almost certainly closed)."""
    MAX_AGE_SEC = 7200
    while True:
        time.sleep(60)
        now = time.time()
        with _live_hls_lock:
            for session_id, procs in list(_live_hls_processes.items()):
                alive = []
                for p in procs:
                    if p.poll() is not None:
                        continue  # already dead
                    # Check start time via process create time if available
                    try:
                        import psutil as _ps
                        age = now - _ps.Process(p.pid).create_time()
                        if age > MAX_AGE_SEC:
                            p.terminate()
                            logger.info("[REAPER] Killed stale live-stream PID %d (age %.0fs)", p.pid, age)
                            continue
                    except Exception:
                        pass
                    alive.append(p)
                if alive:
                    _live_hls_processes[session_id] = alive
                else:
                    _live_hls_processes.pop(session_id, None)


def _register_live_process(session_id, proc):
    with _live_hls_lock:
        _live_hls_processes.setdefault(session_id, []).append(proc)


def _is_file_live(filepath, threshold_sec=LIVE_FILE_MTIME_THRESHOLD_SEC):
    try:
        return (time.time() - os.path.getmtime(filepath)) < threshold_sec
    except OSError:
        return False


def start_live_hls(source_file, user_folder, user_session_id):
    """Tail a currently-recording fmp4 file into an event-mode HLS playlist so
    the player keeps pulling new segments as the recording grows (YouTube-live
    behavior). Returns the .m3u8 path as soon as the first segment is on disk.

    Output uses fmp4 HLS segments with -c copy so there's no AAC reencode and
    no MP4→MPEG-TS audio repackaging — the input is fmp4 too, so this is a
    near-zero-cost remux."""
    _kill_session_live_processes(user_session_id)

    seed = f"{int(time.time()*1000):x}"
    output_m3u8 = user_folder / f"{user_session_id}_{seed}_live.m3u8"
    seg_pattern = str(user_folder / f"{user_session_id}_{seed}_%05d.m4s")
    init_filename = f"{user_session_id}_{seed}_init.mp4"
    ffmpeg_log = user_folder / f"{user_session_id}_{seed}_ffmpeg.log"

    tail_proc = subprocess.Popen(
        ["tail", "-c", "+1", "-f", str(source_file)],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )

    ffmpeg_cmd = [
        "ffmpeg", "-y",
        "-loglevel", "warning",
        "-fflags", "+nobuffer+discardcorrupt",
        "-probesize", "1000000",
        "-analyzeduration", "1000000",
        "-f", "mp4",
        "-i", "pipe:0",
        "-c", "copy",
        "-f", "hls",
        "-hls_time", "2",
        "-hls_list_size", "0",          # event-mode: keep all segments (DVR scrubback)
        "-hls_flags", "omit_endlist+independent_segments+temp_file",
        "-hls_playlist_type", "event",
        "-hls_segment_type", "fmp4",
        "-hls_fmp4_init_filename", init_filename,
        "-hls_segment_filename", seg_pattern,
        "-flush_packets", "1",
        str(output_m3u8),
    ]

    ffmpeg_proc = subprocess.Popen(
        ffmpeg_cmd,
        stdin=tail_proc.stdout,
        stdout=subprocess.DEVNULL,
        stderr=open(str(ffmpeg_log), "w"),
    )
    # Transfer pipe ownership to ffmpeg so tail exits cleanly when ffmpeg dies.
    tail_proc.stdout.close()

    _register_live_process(user_session_id, tail_proc)
    _register_live_process(user_session_id, ffmpeg_proc)

    # Return as soon as the first segment is in the playlist — the player will
    # keep polling (no-cache headers) and pick up later segments as ffmpeg
    # appends them.
    t0 = time.time()
    STARTUP_TIMEOUT = 15.0
    while time.time() - t0 < STARTUP_TIMEOUT:
        if ffmpeg_proc.poll() is not None:
            logger.error(
                f"Live HLS ffmpeg exited early (code={ffmpeg_proc.returncode}); "
                f"see {ffmpeg_log}"
            )
            break
        if output_m3u8.exists():
            try:
                with open(output_m3u8) as pf:
                    if '#EXTINF:' in pf.read():
                        break
            except OSError:
                pass
        time.sleep(0.02)

    logger.info(f"Live HLS ready in {time.time()-t0:.2f}s for {source_file}")
    return output_m3u8


def start_live_h264_transcode(source_live_m3u8, user_folder, user_session_id,
                              source_folder_name):
    """On-demand H.264 HLS transcoder for the live tail of an MPEG-2 source.

    Reads the recording's live/live.m3u8 (which contains MPEG-2 video bytes
    that browsers can't decode) and writes a per-session H.264 HLS playlist
    under user_data/<session_id>/live_h264_<source>/. Idempotent: if a process
    is already running for this (session, source) pair and is healthy, the
    existing playlist path is returned.

    The reaper thread (see _live_h264_reaper) kills sessions whose last_seen
    is older than LIVE_H264_IDLE_KILL_SEC, so tabs the user closed don't leak
    a transcoder."""
    key = (user_session_id, source_folder_name)
    now = time.time()

    with _live_h264_lock:
        existing = _live_h264_sessions.get(key)
        if existing:
            proc = existing["proc"]
            m3u8 = existing["m3u8"]
            if proc.poll() is None and m3u8.exists():
                existing["last_seen"] = now
                return m3u8
            # Stale — clean up and respawn.
            try:
                proc.terminate()
            except Exception:
                pass
            _live_h264_sessions.pop(key, None)

    safe_name = re.sub(r'[^A-Za-z0-9_-]+', '_', source_folder_name)
    out_dir = user_folder / f"live_h264_{safe_name}"
    out_dir.mkdir(parents=True, exist_ok=True)
    output_m3u8 = out_dir / "live.m3u8"
    seg_pattern = str(out_dir / "seg_%05d.ts")
    ffmpeg_log = out_dir / "ffmpeg.log"

    # Clear any stale fragments from a previous run that crashed/was killed.
    for old in out_dir.glob("seg_*.ts"):
        try: old.unlink()
        except OSError: pass
    try: output_m3u8.unlink()
    except OSError: pass

    if _nvenc_available():
        v_opts = [
            "-c:v", "h264_nvenc",
            "-preset", "p4", "-rc", "cbr", "-b:v", "2M",
            "-g", "48", "-keyint_min", "48", "-forced-idr", "1",
        ]
    else:
        v_opts = [
            "-c:v", "libx264",
            "-preset", "ultrafast", "-tune", "zerolatency", "-crf", "23",
            "-g", "48", "-keyint_min", "48",
        ]

    ffmpeg_cmd = [
        "ffmpeg", "-y",
        "-loglevel", "warning",
        "-fflags", "+nobuffer+discardcorrupt",
        "-live_start_index", "-3",
        "-i", str(source_live_m3u8),
        "-map", "0:v:0", "-map", "0:a?",
        *v_opts,
        "-c:a", "aac", "-b:a", "128k", "-ac", "2",
        "-f", "hls",
        "-hls_time", "2",
        "-hls_list_size", "10",
        "-hls_flags", "delete_segments+omit_endlist+independent_segments+temp_file",
        "-hls_segment_filename", seg_pattern,
        str(output_m3u8),
    ]

    proc = subprocess.Popen(
        ffmpeg_cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=open(str(ffmpeg_log), "w"),
    )

    with _live_h264_lock:
        _live_h264_sessions[key] = {
            "proc": proc,
            "m3u8": output_m3u8,
            "out_dir": out_dir,
            "started_at": now,
            "last_seen": now,
        }
    # Intentionally NOT registered via _register_live_process: that pool is
    # for tail+ffmpeg pairs killed when the session starts a NEW live HLS
    # (start_live_hls). Our transcoder needs to persist across /api/recordings
    # polls — the reaper handles cleanup based on last_seen heartbeat.

    # Wait briefly for the first segment so the player's initial request
    # actually gets data — otherwise hls.js retries with backoff and the
    # user sees a 5-10 s delay before playback starts.
    t0 = time.time()
    STARTUP_TIMEOUT = 12.0
    while time.time() - t0 < STARTUP_TIMEOUT:
        if proc.poll() is not None:
            logger.error(
                f"Live H.264 transcoder exited early (code={proc.returncode}); "
                f"see {ffmpeg_log}"
            )
            break
        if output_m3u8.exists():
            try:
                with open(output_m3u8) as pf:
                    if '#EXTINF:' in pf.read():
                        break
            except OSError:
                pass
        time.sleep(0.05)

    logger.info(
        f"Live H.264 transcode ready in {time.time()-t0:.2f}s for {source_folder_name} "
        f"(session={user_session_id}, nvenc={_nvenc_available()})"
    )
    return output_m3u8


def _live_h264_reaper():
    """Daemon: kills live-h264 transcoders that haven't been polled by
    /api/recordings within LIVE_H264_IDLE_KILL_SEC. Catches tab-close /
    navigation-away leaks."""
    while True:
        time.sleep(30)
        now = time.time()
        stale_keys = []
        with _live_h264_lock:
            for key, info in list(_live_h264_sessions.items()):
                proc = info["proc"]
                if proc.poll() is not None:
                    stale_keys.append((key, info, "exited"))
                elif now - info["last_seen"] > LIVE_H264_IDLE_KILL_SEC:
                    stale_keys.append((key, info, "idle"))
            for key, _info, _why in stale_keys:
                _live_h264_sessions.pop(key, None)
        for key, info, why in stale_keys:
            sid, source_name = key
            logger.info(
                f"[LIVE-H264] Reaping {source_name} session={sid} reason={why}"
            )
            proc = info["proc"]
            if proc.poll() is None:
                try:
                    proc.terminate()
                    try: proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                except Exception:
                    pass
            try:
                shutil.rmtree(info["out_dir"], ignore_errors=True)
            except Exception:
                pass


def resegment_for_playback(date_folder, filtered_files, user_folder, user_session_id):
    """
    Concat multiple hourly segments into MPEG-TS HLS chunks for the player.

    Pure remux (`-c copy`) — ffmpeg auto-applies the h264_mp4toannexb and AAC
    ASC→ADTS bitstream filters going mp4 → mpegts, so no transcoding work
    happens for either stream. Roughly disk-IO-bound, ~1-2s for a 1-hour
    slot vs. ~10s with audio re-encoding.

    Non-live slots are cached at <source>/_resegment_cache/<date>/<hour>/ so
    a repeat click of the same broken hour returns instantly. The cache is
    keyed on `(source, date, hour)` and invalidated by mtime: if any input
    file is newer than the cached playlist, we rebuild.

    Live extension is served by the recording-time live HLS at
    <source>/live/live.m3u8 (see /api/recordings); this function is not in
    that path.

    Returns (m3u8_path, from_time_str, to_time_str, is_live).
    """
    def _extract_time(fname):
        try:
            return datetime.strptime(fname.replace(SEGMENT_EXT, ''), SEGMENT_TIME_FMT)
        except Exception:
            return datetime.min

    sorted_files = sorted(filtered_files, key=_extract_time)
    full_paths   = [os.path.join(date_folder, f) for f in sorted_files]

    from_time = _extract_time(sorted_files[0]).strftime('%H:%M:%S') if sorted_files else None
    to_time   = _extract_time(sorted_files[-1]).strftime('%H:%M:%S') if sorted_files else None

    is_live = bool(full_paths) and _is_file_live(full_paths[-1])

    # ---- Cache lookup (non-live only — live slots have a growing tail) ----
    cache_playlist = None
    cache_seg_pattern = None
    if not is_live and sorted_files:
        recording_folder = get_setting("recording_folder", "/mnt/RECORD")
        # date_folder is "<recording_folder>/<source>/<YYYYMMDD>".
        source = os.path.basename(os.path.dirname(date_folder))
        folder_date = os.path.basename(date_folder)
        # Bucket by clock-hour from the first file's HHMMSS prefix.
        first_hms = sorted_files[0].replace(SEGMENT_EXT, '')
        hour_str = first_hms[:2] if len(first_hms) >= 2 else "00"
        cache_dir = Path(recording_folder) / source / "_resegment_cache" / folder_date / hour_str
        cache_playlist = cache_dir / "playlist.m3u8"
        cache_seg_pattern = str(cache_dir / "seg_%05d.ts")

        if cache_playlist.exists():
            try:
                cache_mtime = cache_playlist.stat().st_mtime
                stale = any(os.path.getmtime(p) > cache_mtime for p in full_paths)
            except OSError:
                stale = True
            if not stale:
                logger.info(f"resegment cache HIT: {cache_playlist}")
                return cache_playlist, from_time, to_time, is_live
            # Stale — blow away cache and rebuild.
            try:
                for p in cache_dir.glob("*"):
                    p.unlink()
            except OSError:
                pass

    # ---- Decide output paths: cache dir for non-live, per-session for live ----
    seed = f"{int(time.time()*1000):x}"
    if not is_live and cache_playlist is not None:
        cache_dir.mkdir(parents=True, exist_ok=True)
        seg_pattern = cache_seg_pattern
        output_m3u8 = cache_playlist
    else:
        seg_pattern = str(user_folder / f"{user_session_id}_{seed}_%05d.ts")
        output_m3u8 = user_folder / f"{user_session_id}_{seed}_playlist.m3u8"

    concat_file = user_folder / f"{user_session_id}_{seed}_concat.txt"
    with open(concat_file, 'w') as cf:
        for p in full_paths:
            cf.write(f"file '{p}'\n")

    phase1_log = user_folder / f"{user_session_id}_{seed}_phase1.log"
    phase1_cmd = [
        'ffmpeg', '-y',
        '-loglevel', 'warning',
        '-probesize', '1000000',
        '-analyzeduration', '500000',
        '-f', 'concat', '-safe', '0',
        '-i', str(concat_file),
        # Pure remux: ffmpeg auto-applies h264_mp4toannexb (video) and
        # AAC ASC→ADTS (audio) bitstream filters for mp4 → mpegts. No
        # transcoding, no AAC encoder spin-up — ~5-10× faster than the
        # previous `-c:a aac -b:a 128k` path.
        '-c', 'copy',
        '-f', 'hls',
        '-hls_time', '2',
        '-hls_list_size', '0',
        '-hls_flags', 'temp_file+independent_segments',
        '-hls_playlist_type', 'event',
        '-hls_segment_filename', seg_pattern,
        str(output_m3u8),
    ]

    t0 = time.time()
    phase1 = subprocess.Popen(
        phase1_cmd,
        stdout=subprocess.DEVNULL,
        stderr=open(str(phase1_log), "w"),
    )

    # Return as soon as the first segment is on disk.
    STARTUP_TIMEOUT = 30.0
    while time.time() - t0 < STARTUP_TIMEOUT:
        if phase1.poll() is not None and phase1.returncode != 0:
            logger.error(
                f"resegment phase1 ffmpeg exited early (code={phase1.returncode}); "
                f"see {phase1_log}"
            )
            break
        if output_m3u8.exists():
            try:
                with open(output_m3u8) as pf:
                    if '#EXTINF:' in pf.read():
                        break
            except OSError:
                pass
        time.sleep(0.02)
    logger.info(
        f"Re-segment ready in {time.time()-t0:.2f}s "
        f"({len(sorted_files)} input file(s); ffmpeg continues in background)"
    )

    return output_m3u8, from_time, to_time, is_live


@app.route("/api/recordings", methods=["GET"])
def api_recordings():
    """List recordings filtered by source, date, and optional time range."""
    logging.info("=== /api/recordings called ===")

    recording_folder = get_setting("recording_folder", "/mnt/RECORD")
    source_filter = request.args.get("source")
    date_filter = request.args.get("date")
    from_sec = request.args.get("from", type=int)
    to_sec = request.args.get("to", type=int)
    user_session_id = request.args.get("session_id")  

    logging.info(f"Params: source={source_filter}, date={date_filter}, from={from_sec}, to={to_sec}")

    if not source_filter or not date_filter:
        logging.warning("Missing source or date")
        return jsonify({"error": "Missing source or date"}), 400

    folder_date = _to_folder_date(date_filter)
    date_folder = os.path.join(recording_folder, source_filter, folder_date)
    if not os.path.exists(date_folder):
        logging.warning(f"Date folder not found: {date_folder}")
        return jsonify({"error": "Date folder not found"}), 404
    
    # ---- user-specific temp folder ----
    user_folder = get_user_session_folder(user_session_id)

    all_segment_files = [f for f in os.listdir(date_folder) if f.endswith(SEGMENT_EXT)]
    if not all_segment_files:
        logging.info("No segment files found")
        return jsonify([])

    parsed_files = []
    for f in all_segment_files:
        m = SEGMENT_RE.match(f)
        if not m:
            continue
        try:
            t = datetime.strptime(m.group(1), SEGMENT_TIME_FMT)
            # Sort key: (clock-time, part-rank). Part rank orders the parts
            # of one hour deterministically: HH00_p1 < HH00_p2 < ... < HH00
            # (the live head, no _pN, comes last). This matters because the
            # live-HLS substitution below replaces sources[-1] expecting it
            # to be the currently-recording file, and the player auto-advances
            # source by source in array order.
            part_n = m.group(2)
            part_rank = (0, int(part_n)) if part_n is not None else (1, 0)
            parsed_files.append((f, None, 3600, t, part_rank))
        except ValueError:
            continue

    if not parsed_files:
        logging.info("No parsed_files found")
        return jsonify([])

    parsed_files.sort(key=lambda x: (x[3], x[4]))

    # Determine time window
    if from_sec is None:
        from_sec = 0
    if to_sec is None:
        to_sec = 24 * 3600

    logging.info(f"Filtering between {from_sec}s and {to_sec}s")

    # Include any file whose on-disk coverage overlaps [from_sec, to_sec).
    # We can't assume slot.from_sec == file.filename_start anymore — the
    # content-aware /api/recording_slots reports actual_start (= mtime −
    # duration), which can be later than filename_start when ffmpeg started
    # writing mid-minute. Use interval-overlap so the file still matches the
    # slot the UI built from it.
    def _t_to_sec(t):
        return t.hour * 3600 + t.minute * 60 + t.second

    def _file_end_sec(fname, t):
        next_hour = ((_t_to_sec(t) // 3600) + 1) * 3600
        try:
            mt = datetime.fromtimestamp(os.path.getmtime(os.path.join(date_folder, fname)))
        except OSError:
            return next_hour
        if mt.strftime("%Y%m%d") != folder_date:
            return next_hour
        mt_sec = mt.hour * 3600 + mt.minute * 60 + mt.second
        return min(mt_sec, next_hour)

    filtered_files = [
        f for f, _rec, _dur, t, _rank in parsed_files
        if _t_to_sec(t) < to_sec and _file_end_sec(f, t) > from_sec
    ]

    if not filtered_files:
        logging.info("No files found in selected range")
        return jsonify([])

    # Build per-file source descriptors. The frontend's custom timeline
    # swaps between sources on click / on `ended` — no ffmpeg concatenation
    # needed, since each archive .mp4 is independently playable.
    last_file_path = os.path.join(date_folder, filtered_files[-1])
    slot_is_live = _is_file_live(last_file_path)
    recording_root = Path(recording_folder)
    source_live_m3u8 = recording_root / source_filter / "live" / "live.m3u8"
    has_live_hls = slot_is_live and source_live_m3u8.exists() and _is_file_live(str(source_live_m3u8))

    # wallStart/wallEnd must reflect the file's ACTUAL on-disk content range,
    # not the filename. ffmpeg names a segment by the strftime-formatted minute
    # at which it opens the file — but with -reset_timestamps 1 the file's
    # PTS-0 frame represents the moment the first packet arrived, which lags
    # the filename's :00 by however long the input probe took (often tens of
    # seconds). The player computes playerTime = wall − wallStart, so a
    # filename-based wallStart causes a seek skew equal to that probe lag,
    # and clicks near the file's tail seek past the end → player hangs.
    # Mirror the content-aware (mtime − duration) logic from /api/recording_slots.
    sources = []
    recordings_hour_meta = {}
    for fname in filtered_files:
        m = SEGMENT_RE.match(fname)
        if not m:
            continue
        try:
            hhmm = m.group(1)
            hour = int(hhmm[:2])
            minute = int(hhmm[2:])
        except ValueError:
            continue
        filename_start_sec = hour * 3600 + minute * 60
        next_hour = (hour + 1) * 3600
        full_path = os.path.join(date_folder, fname)

        if hour not in recordings_hour_meta:
            hm = _read_hour_meta(date_folder, hour)
            recordings_hour_meta[hour] = {p.get("file"): p for p in hm.get("parts", [])}
        meta_entry = recordings_hour_meta[hour].get(fname) or {}

        try:
            mtime_dt = datetime.fromtimestamp(os.path.getmtime(full_path))
            if mtime_dt.strftime("%Y%m%d") == folder_date:
                mtime_sec = mtime_dt.hour * 3600 + mtime_dt.minute * 60 + mtime_dt.second
            else:
                mtime_sec = next_hour
        except OSError:
            mtime_sec = next_hour
        we = max(filename_start_sec, min(mtime_sec, next_hour))

        if isinstance(meta_entry.get("actual_start_sec_in_day"), (int, float)):
            ws = max(filename_start_sec,
                     min(int(meta_entry["actual_start_sec_in_day"]), we))
            dur = meta_entry.get("duration_sec")
            if isinstance(dur, (int, float)) and dur > 0:
                meta_end = min(ws + int(dur), next_hour)
                we = max(we, meta_end)
        else:
            ws = _get_segment_actual_start_sec(full_path, filename_start_sec, we)

        rel = Path(full_path).relative_to(recording_root).as_posix()
        sources.append({
            "wallStart": ws,
            "wallEnd": we,
            "url": f"/recordings_rout/{rel}",
            "type": "video/mp4",
            "isLive": False,
        })

    # If the slot is live and the recording's companion live HLS is active,
    # the LAST .mp4 source is the currently-recording file — replace it with
    # the live HLS, which keeps appending data and lets the player follow
    # along without re-loading.
    if has_live_hls and sources:
        # MPEG-2 sources: browsers can't decode mpeg2video, so the raw
        # live/live.m3u8 is unplayable. Substitute an on-demand H.264
        # transcoded HLS per session, reusing the existing per-tab session_id
        # to keep one transcoder per viewing tab.
        codec = _get_source_codec_for_path(f"{source_filter}/_")
        if codec in ('mpeg2video', 'mpeg2') and user_session_id:
            try:
                transcoded_m3u8 = start_live_h264_transcode(
                    source_live_m3u8, user_folder,
                    user_session_id, source_filter,
                )
                rel = transcoded_m3u8.relative_to(Path.cwd()).as_posix()
                live_url = f"/recordings_rout/{rel}"
            except Exception as exc:
                logger.warning(
                    f"Live H.264 transcode failed for {source_filter}: {exc} — "
                    f"falling back to direct (likely unplayable) HLS"
                )
                rel = source_live_m3u8.relative_to(recording_root).as_posix()
                live_url = f"/recordings_rout/{rel}"
        else:
            rel = source_live_m3u8.relative_to(recording_root).as_posix()
            live_url = f"/recordings_rout/{rel}"
        sources[-1] = {
            "wallStart": sources[-1]["wallStart"],
            "wallEnd": None,
            "url": live_url,
            "type": "application/x-mpegURL",
            "isLive": True,
        }

    if not sources:
        return jsonify({"error": "No playable sources"}), 404

    primary = sources[0]
    m_first = SEGMENT_RE.match(filtered_files[0])
    from_time = datetime.strptime(m_first.group(1), SEGMENT_TIME_FMT).strftime('%H:%M:%S') if m_first else None
    try:
        to_time = datetime.fromtimestamp(os.path.getmtime(last_file_path)).strftime('%H:%M:%S')
    except OSError:
        to_time = None

    return jsonify([{
        "playlist_url": primary["url"],
        "from_time": from_time,
        "to_time": to_time,
        "transcode": False,
        "type": primary["type"],
        "is_live": slot_is_live,
        "sources": sources,
    }])

@app.route("/api/download_video", methods=["GET"])
def api_download_video():
    """
    Download combined video (MP4) for a given source, date, and time range.
    Concatenates matching segment files (transcoded for download).
    If the total duration exceeds the requested range, trims the last segment.
    """
    logging.info("=== /api/download_video called ===")

    recording_folder = get_setting("recording_folder", "/mnt/RECORD")
    source_filter = request.args.get("source")
    date_filter = request.args.get("date")
    from_sec = request.args.get("from", type=int)
    to_sec = request.args.get("to", type=int)
    user_session_id = request.args.get("session_id")  
    logging.info(f"from_sec={from_sec}  to_sec={to_sec}")

    if not source_filter or not date_filter:
        return jsonify({"error": "Missing source or date"}), 400

    folder_date = _to_folder_date(date_filter)
    date_folder = os.path.join(recording_folder, source_filter, folder_date)
    if not os.path.exists(date_folder):
        return jsonify({"error": "Date folder not found"}), 404

    all_segment_files = [f for f in os.listdir(date_folder) if f.endswith(SEGMENT_EXT)]
    if not all_segment_files:
        return jsonify({"error": "No segment files found"}), 404

    import json as _json

    # Each entry: (full_input_path, dur_sec, start_sec_in_day, sort_key)
    parsed_files = []

    for f in all_segment_files:
        m = SEGMENT_RE.match(f)
        if not m:
            continue
        input_path = os.path.join(date_folder, f)
        if os.path.exists(input_path + ".nomoov"):
            logging.info(f"[download] skipping {f} (no moov / still recording)")
            continue
        try:
            t = datetime.strptime(m.group(1), SEGMENT_TIME_FMT)
            start_sec = t.hour * 3600 + t.minute * 60 + t.second
            part_n = m.group(2)
            sort_key = (0, int(part_n)) if part_n is not None else (1, 0)
            dur = 3600
            meta_path = input_path + ".meta.json"
            if os.path.exists(meta_path):
                try:
                    with open(meta_path) as _mf:
                        _meta = _json.load(_mf)
                    if _meta.get("actual_start_sec_in_day") is not None:
                        start_sec = float(_meta["actual_start_sec_in_day"])
                    if _meta.get("duration_sec"):
                        dur = float(_meta["duration_sec"])
                except Exception:
                    pass
            parsed_files.append((input_path, dur, start_sec, sort_key))
        except ValueError:
            continue

    # For each .nomoov (currently-recording) MP4, its HLS .ts files in live/
    # are the only readable copy of that content.  Parse live.m3u8 and map
    # segments to wall-clock time using actual_start_sec_in_day as the anchor.
    live_dir = os.path.join(recording_folder, source_filter, "live")
    m3u8_path = os.path.join(live_dir, "live.m3u8")
    if os.path.exists(m3u8_path):
        for f in all_segment_files:
            nomoov_path = os.path.join(date_folder, f) + ".nomoov"
            if not os.path.exists(nomoov_path):
                continue
            meta_path = os.path.join(date_folder, f) + ".meta.json"
            if not os.path.exists(meta_path):
                continue
            try:
                with open(meta_path) as _mf:
                    _meta = _json.load(_mf)
                hls_anchor = float(_meta["actual_start_sec_in_day"])
            except Exception:
                continue
            # Parse live.m3u8 — only the segments still on disk matter.
            try:
                with open(m3u8_path) as _mf:
                    lines = _mf.read().splitlines()
                hls_segs, pending_dur = [], None
                for line in lines:
                    if line.startswith("#EXTINF:"):
                        try:
                            pending_dur = float(line.split(":")[1].rstrip(","))
                        except Exception:
                            pending_dur = None
                    elif line.strip() and not line.startswith("#"):
                        seg_name = line.strip()
                        if seg_name.endswith(".ts") and not seg_name.endswith(".tmp"):
                            hls_segs.append((seg_name, pending_dur))
                            pending_dur = None
            except Exception:
                continue
            # Map each .ts to its wall-clock start time.
            wall = hls_anchor
            for seg_name, seg_dur in hls_segs:
                if seg_dur is None:
                    continue
                seg_path = os.path.join(live_dir, seg_name)
                if os.path.exists(seg_path):
                    parsed_files.append((seg_path, seg_dur, wall, (2, 0)))
                wall += seg_dur

    if not parsed_files:
        return jsonify({"error": "No valid segment files found"}), 404

    parsed_files.sort(key=lambda x: (x[2], x[3]))  # by start_sec, then sort_key

    if from_sec is None:
        from_sec = 0
    if to_sec is None:
        to_sec = 24 * 3600

    target_duration = to_sec - from_sec
    if target_duration <= 0:
        return jsonify({"error": "Invalid time range"}), 400

    if not user_session_id:
        return jsonify({"error": "Missing session_id"}), 400

    selected_files = []  # List of (concat_path: str, clip_dur: int, is_temp: bool)
    total_duration = 0
    user_folder_path = Path(get_user_session_folder(user_session_id))

    for input_path, dur, file_start_sec, _rank in parsed_files:
        file_end_sec = file_start_sec + dur

        if file_end_sec <= from_sec:
            continue
        if file_start_sec >= to_sec:
            break

        overlap_start_sec = max(file_start_sec, from_sec)
        overlap_end_sec = min(file_end_sec, to_sec)
        if overlap_start_sec >= overlap_end_sec:
            continue

        seek_sec = overlap_start_sec - file_start_sec
        clip_dur = overlap_end_sec - overlap_start_sec

        # Always produce an .mp4 clip so the concat list is homogeneous.
        # .ts files (from HLS fallback) need container remux even when no time
        # trimming is required — mixing .ts and .mp4 in ffmpeg concat is fragile.
        needs_remux = input_path.endswith(".ts")
        needs_trim  = seek_sec > 0 or clip_dur < dur

        if not needs_remux and not needs_trim:
            concat_path = input_path
            is_temp = False
        else:
            base_name = os.path.splitext(os.path.basename(input_path))[0]
            temp_mp4  = user_folder_path / f"tmp_clip_{base_name}.mp4"
            cmd_trim  = ["ffmpeg", "-y"]
            if seek_sec > 0:
                cmd_trim += ["-ss", str(seek_sec)]
            cmd_trim += ["-i", input_path]
            if needs_trim and clip_dur < dur:
                cmd_trim += ["-t", str(clip_dur)]
            cmd_trim += ["-c", "copy", str(temp_mp4)]

            logging.info(f"Preparing segment: {' '.join(cmd_trim)}")
            result = subprocess.run(cmd_trim, capture_output=True, text=True)
            if result.returncode != 0:
                logging.error(f"Failed to prepare segment: {result.stderr}")
                return jsonify({"error": "Failed to prepare segment", "details": result.stderr[-2000:]}), 500

            concat_path = str(temp_mp4)
            is_temp = True

        selected_files.append((concat_path, clip_dur, is_temp))
        total_duration += clip_dur

    if not selected_files:
        return jsonify({"error": "No files in given time range"}), 404

    # Create concat list in the user session folder (not shared recording dir)
    output_mp4 = user_folder_path / f"{source_filter}_{date_filter}_{from_sec}-{to_sec}.mp4"
    concat_list_path = str(user_folder_path / "concat_list.txt")
    with open(concat_list_path, "w", encoding="utf-8") as concat_file:
        for concat_path, _, _ in selected_files:
            abs_path = os.path.abspath(concat_path)
            concat_file.write(f"file '{Path(abs_path).as_posix()}'\n")

    # Stream-copy (no re-encode) — fast, lossless, works for h264/aac sources.
    cmd_concat = [
        "ffmpeg", "-y",
        "-f", "concat", "-safe", "0",
        "-i", concat_list_path,
        "-c", "copy",
        "-movflags", "+faststart",
        str(output_mp4)
    ]

    logging.info(f"Running FFmpeg concat: {' '.join(cmd_concat)}")
    result = subprocess.run(cmd_concat, capture_output=True, text=True)
    if result.returncode != 0:
        logging.error(f"FFmpeg concat failed: {result.stderr}")
        return jsonify({"error": "Failed to create MP4", "details": result.stderr[-2000:]}), 500

    # Clean up temp clips (concat list cleaned below)
    for concat_path, _, is_temp in selected_files:
        if is_temp:
            try:
                os.remove(concat_path)
            except OSError:
                pass

    try:
        os.remove(concat_list_path)
    except OSError:
        pass

    # Timestamps for response (absolute day times)
    day_start = datetime.strptime("00-00-00", "%H-%M-%S")
    from_dt = day_start + timedelta(seconds=from_sec)
    actual_end_sec = from_sec + total_duration
    to_dt = day_start + timedelta(seconds=actual_end_sec)

    # Build download URL relative to project root
    project_root = Path.cwd()
    rel_mp4 = output_mp4.relative_to(project_root).as_posix()
    download_url = f"/recordings_rout/{rel_mp4}"

    return jsonify({
        "download_url": download_url,
        "from_time": from_dt.strftime("%H:%M:%S"),
        "to_time": to_dt.strftime("%H:%M:%S"),
        "file_count": len(selected_files),
        "final_duration_sec": total_duration
    })

USER_DATA_ROOT = Path.cwd() / "user_data"  
def get_user_session_folder(session_id: str) -> Path:
    if not session_id:
        raise ValueError("session_id is required")
    folder = USER_DATA_ROOT / session_id
    folder.mkdir(parents=True, exist_ok=True)
    return folder


@app.route("/api/process_stats")
def api_process_stats():
    now = time.time()
    current_hour = datetime.now().hour
    results = []

    with recording_lock:
        snapshot = list(active_recordings.items())

    # Single bulk query for all source names
    if snapshot:
        ids = [sid for sid, _ in snapshot]
        placeholders = ",".join("?" * len(ids))
        name_rows = query_db(
            f"SELECT id, name FROM input_sources WHERE id IN ({placeholders})", ids
        )
        id_to_name = {r["id"]: r["name"] for r in name_rows} if name_rows else {}
    else:
        id_to_name = {}

    # Evict stale PIDs from the psutil cache
    active_pids = {info["process"].pid for _, info in snapshot if info.get("process")}
    for pid in list(_psutil_proc_cache):
        if pid not in active_pids:
            _psutil_proc_cache.pop(pid, None)

    for source_id, info in snapshot:
        proc = info.get("process")
        if proc is None or proc.poll() is not None:
            continue
        pid = proc.pid
        started_at = info.get("started_at", now)

        entry = {
            "source_id": source_id,
            "pid": pid,
            "uptime_sec": int(now - started_at),
            "cpu_percent": None,
            "mem_mb": None,
            "disk_write_mb": None,
            "name": id_to_name.get(source_id, f"source_{source_id}"),
        }
        try:
            # Reuse cached Process so cpu_percent has a prior sample each call
            ps = _psutil_proc_cache.get(pid)
            if ps is None:
                ps = psutil.Process(pid)
                ps.cpu_percent(interval=None)  # seed — first call always returns 0
                _psutil_proc_cache[pid] = ps

            io  = ps.io_counters()
            mem = ps.memory_info()
            entry["cpu_percent"] = round(ps.cpu_percent(interval=None), 1)
            entry["mem_mb"]      = round(mem.rss / 1024 / 1024, 1)

            # Reset segment baseline at each hour boundary
            with recording_lock:
                rec = active_recordings.get(source_id)
                if rec is not None and rec.get("seg_hour") != current_hour:
                    rec["seg_io_baseline"] = io.write_bytes
                    rec["seg_hour"] = current_hour
                seg_baseline = (rec or {}).get("seg_io_baseline", 0)

            entry["disk_write_mb"] = round((io.write_bytes - seg_baseline) / 1024 / 1024, 1)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            _psutil_proc_cache.pop(pid, None)

        results.append(entry)

    results.sort(key=lambda x: x["name"])
    return jsonify(results)


@app.route("/api/system_stats")
def system_stats():
    now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')

    # System stats (unchanged)
    cpu = psutil.cpu_percent(interval=0.3)
    ram = psutil.virtual_memory().percent
    record_folder = get_setting("recording_folder", "/mnt/RECORD")
    try:
        disk = shutil.disk_usage(record_folder)
        disk_total = disk.total
        disk_used = disk.used
        disk_percent = round((disk_used / disk_total) * 100, 1)
    except (FileNotFoundError, PermissionError):
        disk = shutil.disk_usage("/")
        disk_total = disk.total
        disk_used = disk.used
        disk_percent = round((disk_used / disk_total) * 100, 1)
    net = psutil.net_io_counters()
    #upload_mb = round(net.bytes_sent / 1024 / 1024, 2)
    #download_mb = round(net.bytes_recv / 1024 / 1024, 2)
    upload_gb = round(net.bytes_sent / 1024**3, 2)
    download_gb = round(net.bytes_recv / 1024**3, 2)

    # Use active_recordings as the authoritative running count — the DB status
    # can lag during restarting transitions, causing the displayed count to
    # differ from the source list. active_recordings is always up-to-date.
    with recording_lock:
        live_running_ids = set(active_recordings.keys())
    running_count = len(live_running_ids)

    # One query: all sources joined with their schedule row (if any).
    all_sources_raw = query_db("""
        SELECT i.id, i.name, s.status AS db_status, s.status_msg, s.schedule_slots
        FROM input_sources i
        LEFT JOIN schedules s ON s.source_id = i.id
        ORDER BY i.name
    """)

    all_sources = []
    for src in all_sources_raw:
        sid = src['id']
        if sid in live_running_ids:
            status, msg = 'running', ''
        elif src['schedule_slots'] is None:
            status, msg = 'not scheduled', ''
        elif (src['db_status'] or '') == 'restarting':
            status, msg = 'restarting', src['status_msg'] or ''
        else:
            in_slot = _is_in_active_slot(src['schedule_slots'])
            status = 'error' if in_slot else 'completed'
            msg = src['status_msg'] or ''
        all_sources.append({'name': src['name'], 'status': status, 'status_msg': msg})

    error_count     = sum(1 for s in all_sources if s['status'] == 'error')
    restart_count   = sum(1 for s in all_sources if s['status'] == 'restarting')
    completed_count = sum(1 for s in all_sources if s['status'] == 'completed')

    return jsonify({
        "cpu": cpu,
        "ram": ram,
        "disk_percent": disk_percent,
        "disk_free_gb": round((disk_total - disk_used) / 1024**3, 1),
        "disk_total_gb": round(disk_total / 1024**3, 1),
        "upload_gb": upload_gb,
        "download_gb": download_gb,
        "recording_summary": {
            "running":     running_count,
            "restarting":  restart_count,
            "error":       error_count,
            "completed":   completed_count,
            "total":       len(all_sources),
            "total_active": running_count + error_count + restart_count,
        },
        "all_sources": all_sources,   # every source with its current status
    })


# -------- Run DB init if needed --------
if not os.path.exists(DB):
    logger.info("Database not found — running init_db.py...")
    init_db()

   
# ------------------- Main -------------------

if __name__ == "__main__":
    threading.Thread(target=resume_running_recordings, daemon=True).start()
        # === ADD THIS LINE TO SETUP DAILY JOBS ===
    setup_daily_jobs(get_setting, query_db, scheduler)
    #setup_transcoding_job(get_setting, query_db, scheduler,lock)

     # START THE FFMPEG SUPERVISOR HERE
    threading.Thread(
        target=ffmpeg_supervisor,
        args=(active_recordings, recording_schedules, recording_lock,
            start_recording, update_recording_status_on_schedule_db),
        daemon=True,
    ).start()

    threading.Thread(
        target=start_gap_checker,
        args=(active_recordings, recording_schedules, recording_lock,
            start_recording, update_recording_status_on_schedule_db),
        daemon=True,
    ).start()

    start_actual_start_stamper()

    threading.Thread(target=_faststart_worker, daemon=True, name="faststart-worker").start()

    threading.Thread(target=_live_h264_reaper, daemon=True, name="live-h264-reaper").start()
    threading.Thread(target=_live_process_reaper, daemon=True, name="live-hls-reaper").start()

    logger.info(" Starting Flask app on http://0.0.0.0:5000")
    try:
        app.run(host="0.0.0.0", port=5000, debug=False, use_reloader=False)
    finally:
        # Close all thread-local connections
        if hasattr(thread_local, "db_conn"):
            thread_local.db_conn.close()