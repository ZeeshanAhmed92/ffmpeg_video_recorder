from flask import Flask, render_template, request, jsonify, send_from_directory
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
from collections import defaultdict
from daily_jobs import setup_daily_jobs
from transcoding_job import setup_transcoding_job
from logging.handlers import TimedRotatingFileHandler
from init_db import init_db
import psutil
import shutil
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

recording_lock = threading.Lock()

# Per-session live-HLS tail processes (tail+ffmpeg pairs). Killed when the
# same session requests a new live slot, so we don't accumulate stragglers.
_live_hls_processes = {}
_live_hls_lock = threading.Lock()

# A file is considered "live" if its mtime was updated this recently.
LIVE_FILE_MTIME_THRESHOLD_SEC = 30


# Recorded segment filename convention: HHMM.mp4 (clock-hour of segment start).
# Segments always align to clock hours (-segment_atclocktime 1), so seconds are
# always 00; HHMM is sufficient and produces clean names: 0000.mp4, 0100.mp4 …
SEGMENT_EXT = ".mp4"
SEGMENT_RE = re.compile(r"^(\d{4})\.mp4$")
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
def stop_recording(schedule_data):
    source_id = schedule_data["source_id"]

    with recording_lock:
        info = active_recordings.get(source_id)

        if not info:
            logger.info(f" Recording {source_id} already stopped or not found.")
            #update_recording_status_on_schedule_db( schedule_id, "completed", "Recording already stopped or not found" )
            return

        process = info["process"]

        if process.poll() is None:  # still running
            logger.info(f"Stopping recording for {source_id} at {datetime.now()}")

            try:
                process.terminate()
                process.wait(timeout=10)
                update_recording_status_on_schedule_db( source_id, "completed","Recording stopped successfully")
            except subprocess.TimeoutExpired:
                process.kill()
                update_recording_status_on_schedule_db( source_id, "stop_failed", "Recording force-killed (timeout)")

            logger.info(f" Recording {source_id} stopped successfully.")
        else:
            update_recording_status_on_schedule_db(source_id,"completed","Recording finished" )
            logger.info(f" Recording {source_id} already exited.")

        # Remove from active list
        active_recordings.pop(source_id, None)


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


def get_ytdlp_cookie_opts():
    browser = (get_setting("ytdlp_cookies_from_browser") or "").strip()
    cookiefile = (get_setting("ytdlp_cookies_file") or "").strip()
    if browser:
        return {"cookiesfrombrowser": (browser, None, None, None)}
    if cookiefile:
        return {"cookiefile": cookiefile}
    return {}


def resolve_youtube_url(watch_url):
    """Resolve a YouTube watch URL to a direct CDN HLS playlist URL via yt-dlp."""
    try:
        import yt_dlp
    except ImportError:
        logger.error("yt-dlp is not installed — cannot resolve YouTube URL")
        return None

    fmt = "best[protocol^=m3u8]/best"
    cookie_opts = get_ytdlp_cookie_opts()

    def _extract(opts):
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(watch_url, download=False)
        if info.get("requested_formats"):
            with yt_dlp.YoutubeDL(dict(opts, format=fmt)) as ydl2:
                info = ydl2.extract_info(watch_url, download=False)
        return info.get("url")

    base_opts = {"format": fmt, "quiet": True, "no_warnings": True,
                 "skip_download": True, "noplaylist": True}

    # Primary attempt: use configured cookie settings
    try:
        return _extract({**base_opts, **cookie_opts})
    except Exception as e:
        if not cookie_opts:
            logger.error(f"yt-dlp failed to resolve {watch_url}: {e}")
            return None
        logger.warning(
            f"yt-dlp with browser cookies failed ({e}); "
            "retrying without cookies using ios client"
        )

    # Fallback: logged-in cookies (e.g. Firefox) trigger YouTube PO Token / n-challenge
    # requirements that yt-dlp cannot satisfy without a JS runtime. Retry without
    # cookies — sufficient for public live streams.
    try:
        return _extract(base_opts)
    except Exception as e:
        logger.error(f"yt-dlp failed to resolve {watch_url}: {e}")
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

def get_aspect_ratio_bsf(codec):
    """Return correct aspect ratio bitstream filter args based on codec"""
    if codec == 'h264':
        return ["-bsf:v", "h264_metadata=sample_aspect_ratio=16/9"]
    elif codec == 'mpeg2video':
        return ["-bsf:v", "mpeg2_metadata=display_aspect_ratio=16/9"]
    else:
        return []  # hevc or unknown — skip       

def start_recording(schedule_data, multiDay, cached_codec=None):
    source_id = schedule_data["source_id"]
    source_url = schedule_data["url"]
    record_folder_name  = schedule_data["record_folder_name"]

    with recording_lock:
        # 1 Same source_id already running → skip, but correct any stale status
        if source_id in active_recordings:
            logger.warning(f"Recording already running for source_id {source_id}")
            existing_pid = active_recordings[source_id]["process"].pid
            update_recording_status_on_schedule_db(source_id, "running", "Recording already active", pid=existing_pid)
            return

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
    

    if is_youtube_url(source_url):
        logger.info(f"YouTube source detected — resolving CDN URL for {source_url}")
        resolved = resolve_youtube_url(source_url)
        if not resolved:
            update_recording_status_on_schedule_db(
                source_id, "error", "Failed to resolve YouTube URL"
            )
            return
        ingest_url = resolved
        aspect_bsf = []  # YouTube HLS streams are already correctly tagged
    else:
        ingest_url = source_url
        if cached_codec and cached_codec not in ('NA', 'none', ''):
            codec = cached_codec
            logger.info(f"Using cached codec '{codec}' for {source_url}")
        else:
            codec = detect_stream_codec(source_url)
            if codec:
                execute_db("UPDATE input_sources SET codec=? WHERE id=?", [codec, source_id])
        aspect_bsf = get_aspect_ratio_bsf(codec)

    #cpu recording command
    cmd = [
        "ffmpeg",
        "-nostdin",
        "-y",
        "-timeout", "15000000",
        "-fflags", "+discardcorrupt+genpts",
        "-analyzeduration", "10000000",
        "-probesize", "5000000",
        "-i", ingest_url,

        # Output 1: hourly fragmented-MP4 archive (playable while writing,
        # self-contained). Filenames use HHMMSS so rapid restarts don't
        # overwrite each other.
        "-map", "0",
        "-c:v", "copy",
        "-c:a", "copy",
        *aspect_bsf,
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
        "%Y%m%d/%H%M.mp4",

        # Output 2: live HLS (MPEG-TS, ~1-hour rolling window). Browsers
        # play this directly via /api/recordings; no per-viewer ffmpeg needed.
        # Audio is reencoded to AAC because the mpegts muxer needs ADTS
        # headers (cheap; only the audio is touched).
        # 1800 segments × 2s ≈ 1 hour DVR-scrubback. Steady-state disk per
        # source: ~450 MB at 1 Mbps, ~1.8 GB at 4 Mbps (hard cap via
        # delete_segments).
        "-map", "0",
        "-c:v", "copy",
        "-c:a", "aac", "-b:a", "128k",
        "-f", "hls",
        "-hls_time", "2",
        "-hls_list_size", "1800",
        "-hls_flags", "delete_segments+omit_endlist+independent_segments+temp_file",
        "-hls_segment_filename", "live/seg_%05d.ts",
        "live/live.m3u8",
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
        "%Y%m%d/%H%M.mp4",
    ]

    logging.info(f"🎬 Starting HLS recording for {source_url} "
                 f"(s, folder={source_folder})")

    # Run FFmpeg (blocking) with working directory set to source_folder
    #subprocess.run(cmd, cwd=source_folder)
    #logger.info(f"🎥 Recording finished...")
    process = subprocess.Popen(
        cmd,
        cwd=source_folder,
        stdin=subprocess.DEVNULL,   # Prevent waiting for user input
        stdout=subprocess.DEVNULL,  # Optional: discard output
        stderr=subprocess.DEVNULL,   # <— send to null to avoid blocking
        #stderr=subprocess.PIPE,
        text=True,
        close_fds=True,                    # Close all inherited fds
    )

    with recording_lock:
        active_recordings[source_id] = {
            "process": process,
            "source_url": source_url,
            "hls_time": int(duration),
            "output_dir": source_folder,
        }
        recording_schedules[source_id] = (schedule_data, multiDay)  

    update_recording_status_on_schedule_db(source_id,"running","Recording started successfully",pid=process.pid)


#--------------------schedule logic--------------------

DAY_INDEX = {
    "mon": 0, "tue": 1, "wed": 2,
    "thu": 3, "fri": 4, "sat": 5, "sun": 6
}
DAY_NAME = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
SECONDS_IN_DAY = 86400
SECONDS_IN_WEEK = 7 * SECONDS_IN_DAY

def time_to_seconds(t):
    h, m, s = map(int, t.split(":"))
    if h == 24:  # 24:00:00 → next day
        return SECONDS_IN_DAY
    return h * 3600 + m * 60 + s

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
        if job.id.startswith(f"start_{source_id}_") or job.id.startswith(f"stop_{source_id}_"):
            scheduler.remove_job(job.id)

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

        # START job
        scheduler.add_job(
            _cron_start_recording,
            CronTrigger(day_of_week=start_day, hour=sh, minute=sm, second=ss),
            args=[re_schedule_data, multi_day],
            id=f"start_{source_id}_{idx}",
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
            "[RE-SCHEDULE] Slot | source=%s | %s %02d:%02d:%02d → %s %02d:%02d:%02d",
            source_name,
            DAY_NAME[start_day], sh, sm, ss,
            DAY_NAME[end_day], eh, em, es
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
            with recording_lock:
                recording_schedules[source_id] = (re_schedule_data, multi_day)
            start_recording(re_schedule_data, multiDay=multi_day)
        else:
            logger.info("[RE-SCHEDULE] Recording continues | source=%s", source_name)
    else:
        # No active slot → ensure stopped
        if source_id in active_recordings:
            logger.info("[RE-SCHEDULE] Outside slots → stopping | source=%s", source_name)
            stop_recording(re_schedule_data)

    # Pre-register in recording_schedules so the gap-checker monitors this source
    # even if no slot is active at save time. Without this, a missed/misfired cron
    # at the next slot start leaves the source silent until the same weekday next
    # week. The gap-checker re-evaluates _should_be_recording_now() at check time,
    # so the stored multi_day is a harmless placeholder.
    with recording_lock:
        if source_id not in recording_schedules:
            recording_schedules[source_id] = (re_schedule_data, False)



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
        logger.info("[SCHEDULER] START | source=%s | day=%s | time=%02d:%02d:%02d | multi_day=%s",schedule_data["source_name"],DAY_NAME[start_day],sh, sm, ss,multi_day)
        scheduler.add_job(
            _cron_start_recording,
            CronTrigger(day_of_week=start_day, hour=sh, minute=sm, second=ss),
            args=[schedule_data, multi_day],
            id=f"start_{source_id}_{idx}",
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
    execute_db("""
        UPDATE schedules
        SET status = 'error', status_msg = 'App restarted — will auto-recover'
        WHERE status = 'restarting'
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
        sources = query_db("SELECT * FROM input_sources ORDER BY id")
        for source in sources:
            active_schedules = query_db(
                "SELECT status, status_msg FROM schedules WHERE source_id = ?",
                (source['id'], )
            )
            if active_schedules:
                source['current_status'] = active_schedules[0]['status']
                source['status_msg'] = active_schedules[0]['status_msg']
            else:
                source['current_status'] = 'Not Scheduled'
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
    """Clear the MAX_RESTARTS lockout for a source so it can attempt recording again."""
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
    if recording_path.exists():
        return _serve(recording_path.parent, recording_path.name)

    # 3️⃣ Not found
    logger.warning(f"Recording not found: {filename}")
    return "File not found", 404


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
    
@app.route("/api/recording_slots", methods=["GET"])
def api_recording_slots():
    """One slot per clock-hour. Restart-within-hour files collapse into the
    same slot; the gaps between them are reported as 'missing' time so the UI
    can show interruptions."""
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

    HOUR_SECS = 3600
    now = datetime.now()
    is_today = (now.strftime("%Y%m%d") == folder_date)
    now_sec_in_day = now.hour * 3600 + now.minute * 60 + now.second

    # Build (start_sec, eff_end) per file. eff_end is mtime-based and capped at
    # the next clock-hour boundary — hourly rotation guarantees a cut there.
    file_intervals = []
    for f in all_segment_files:
        m = SEGMENT_RE.match(f)
        if not m:
            continue
        try:
            t = datetime.strptime(m.group(1), SEGMENT_TIME_FMT)
        except ValueError:
            continue
        start_sec = t.hour * 3600 + t.minute * 60 + t.second
        next_hour = ((start_sec // 3600) + 1) * 3600

        try:
            mtime_dt = datetime.fromtimestamp(os.path.getmtime(os.path.join(date_folder, f)))
            if mtime_dt.strftime("%Y%m%d") == folder_date:
                mtime_sec = mtime_dt.hour * 3600 + mtime_dt.minute * 60 + mtime_dt.second
            else:
                mtime_sec = next_hour  # file rolled into next day
        except OSError:
            mtime_sec = next_hour

        eff_end = max(start_sec, min(mtime_sec, next_hour))
        file_intervals.append((start_sec, eff_end))

    if not file_intervals:
        return jsonify([])

    file_intervals.sort()

    # Identify the live file (latest file on today, mtime within threshold).
    # Only the truly-live file's end is extended to "now" — a file whose
    # recording stopped earlier today should end at its real mtime.
    live_file_start = None
    if is_today:
        latest_start = file_intervals[-1][0]
        for f in all_segment_files:
            m = SEGMENT_RE.match(f)
            if not m:
                continue
            try:
                t = datetime.strptime(m.group(1), SEGMENT_TIME_FMT)
            except ValueError:
                continue
            s = t.hour * 3600 + t.minute * 60 + t.second
            if s == latest_start:
                if _is_file_live(os.path.join(date_folder, f)):
                    live_file_start = s
                break

        if live_file_start is not None:
            last_start, last_end = file_intervals[-1]
            live_end = min(now_sec_in_day, ((last_start // HOUR_SECS) + 1) * HOUR_SECS)
            if live_end > last_end:
                file_intervals[-1] = (last_start, live_end)

    # Group by clock-hour
    hour_groups = defaultdict(list)
    for start_sec, eff_end in file_intervals:
        hour_groups[start_sec // HOUR_SECS].append((start_sec, eff_end))

    # Anything ≥1s is reported as a real interruption.
    MIN_GAP_SEC = 1
    result = []

    for hour in sorted(hour_groups.keys()):
        intervals = sorted(hour_groups[hour])

        # Merge overlapping/touching intervals within the hour
        merged = [intervals[0]]
        for s, e in intervals[1:]:
            ps, pe = merged[-1]
            if s <= pe:
                merged[-1] = (ps, max(pe, e))
            else:
                merged.append((s, e))

        slot_from = merged[0][0]
        slot_to = merged[-1][1]

        gaps = []
        for i in range(len(merged) - 1):
            gap_start = merged[i][1]
            gap_end = merged[i + 1][0]
            if gap_end - gap_start >= MIN_GAP_SEC:
                gaps.append({"from_sec": gap_start, "to_sec": gap_end})

        recorded_sec = sum(e - s for s, e in merged)
        missing_sec = max(0, (slot_to - slot_from) - recorded_sec)

        is_live = (live_file_start is not None and
                   live_file_start // HOUR_SECS == hour)

        result.append({
            "from_sec": slot_from,
            "to_sec": slot_to,
            "source": source_filter,
            "date": date_filter,
            "gaps": gaps,
            "recorded_sec": recorded_sec,
            "missing_sec": missing_sec,
            "is_live": is_live,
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
            parsed_files.append((f, None, 3600, t))
        except ValueError:
            continue

    if not parsed_files:
        logging.info("No parsed_files found")
        return jsonify([])

    # Sort by time
    parsed_files.sort(key=lambda x: x[3])

    # Determine time window
    if from_sec is None:
        from_sec = 0
    if to_sec is None:
        to_sec = 24 * 3600

    logging.info(f"Filtering between {from_sec}s and {to_sec}s")

    # Each slot maps 1:1 to a file (its from_sec == the file's start), so include
    # only files whose start falls in [from_sec, to_sec). Integer-second compare
    # avoids the .time() midnight-wrap that hid end-of-day files before.
    def _t_to_sec(t):
        return t.hour * 3600 + t.minute * 60 + t.second

    filtered_files = [
        f for f, rec_session_id, dur, t in parsed_files
        if from_sec <= _t_to_sec(t) < to_sec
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

    sources = []
    for fname in filtered_files:
        m = SEGMENT_RE.match(fname)
        if not m:
            continue
        try:
            t = datetime.strptime(m.group(1), SEGMENT_TIME_FMT)
        except ValueError:
            continue
        ws = t.hour * 3600 + t.minute * 60 + t.second
        full_path = os.path.join(date_folder, fname)
        try:
            mtime_dt = datetime.fromtimestamp(os.path.getmtime(full_path))
            if mtime_dt.strftime("%Y%m%d") == folder_date:
                we = mtime_dt.hour * 3600 + mtime_dt.minute * 60 + mtime_dt.second
            else:
                we = ((ws // 3600) + 1) * 3600  # spilled into next day
        except OSError:
            we = ((ws // 3600) + 1) * 3600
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
        rel = source_live_m3u8.relative_to(recording_root).as_posix()
        sources[-1] = {
            "wallStart": sources[-1]["wallStart"],
            "wallEnd": None,
            "url": f"/recordings_rout/{rel}",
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

    parsed_files = []
    for f in all_segment_files:
        m = SEGMENT_RE.match(f)
        if not m:
            continue
        try:
            t = datetime.strptime(m.group(1), SEGMENT_TIME_FMT)
            start_sec = t.hour * 3600 + t.minute * 60 + t.second
            parsed_files.append((f, None, 3600, t, start_sec))
        except ValueError:
            continue

    if not parsed_files:
        return jsonify({"error": "No valid segment files found"}), 404

    parsed_files.sort(key=lambda x: x[4])  # Sort by start_sec (cumulative seconds from day start)

    if from_sec is None:
        from_sec = 0
    if to_sec is None:
        to_sec = 24 * 3600

    target_duration = to_sec - from_sec
    if target_duration <= 0:
        return jsonify({"error": "Invalid time range"}), 400

    selected_files = []  # List of (concat_path: str, clip_dur: int, is_temp: bool)
    total_duration = 0
    user_folder_path = Path(get_user_session_folder(user_session_id))

    for f, _, dur, t, file_start_sec in parsed_files:
        file_end_sec = file_start_sec + dur

        # Skip segments entirely before the requested range
        if file_end_sec <= from_sec:
            continue

        # No more overlap possible after this
        if file_start_sec >= to_sec:
            break

        overlap_start_sec = max(file_start_sec, from_sec)
        overlap_end_sec = min(file_end_sec, to_sec)
        if overlap_start_sec >= overlap_end_sec:
            continue

        seek_sec = overlap_start_sec - file_start_sec
        clip_dur = overlap_end_sec - overlap_start_sec

        input_path = os.path.join(date_folder, f)

        # Full segment (no trim needed)?
        if seek_sec == 0 and clip_dur == dur:
            concat_path = input_path
            is_temp = False
        else:
            # Trim to a temp copy (fast, no re-encode); preserves the .mp4 container.
            temp_ts = user_folder_path / f"tmp_clip_{f}"
            cmd_trim = ["ffmpeg", "-y"]
            if seek_sec > 0:
                cmd_trim += ["-ss", str(seek_sec)]
            cmd_trim += ["-i", input_path]
            if clip_dur < dur: #if clip_dur < dur - seek_sec:
                cmd_trim += ["-t", str(clip_dur)]
            cmd_trim += ["-c", "copy", str(temp_ts)]

            logging.info(f"Trimming segment: {' '.join(cmd_trim)}")
            result = subprocess.run(cmd_trim, capture_output=True, text=True)
            if result.returncode != 0:
                logging.error(f"Failed to trim segment: {result.stderr}")
                return jsonify({"error": "Failed to trim segment", "details": result.stderr}), 500

            concat_path = str(temp_ts)
            is_temp = True

        selected_files.append((concat_path, clip_dur, is_temp))
        total_duration += clip_dur

    if not selected_files:
        return jsonify({"error": "No files in given time range"}), 404

    # Create concat list
    output_mp4 = user_folder_path / f"{source_filter}_{date_filter}_{from_sec}-{to_sec}.mp4"
    concat_list_path = os.path.join(date_folder, "concat_list.txt")
    with open(concat_list_path, "w", encoding="utf-8") as concat_file:
        for concat_path, _, _ in selected_files:
            abs_path = os.path.abspath(concat_path)
            concat_file.write(f"file '{Path(abs_path).as_posix()}'\n")

    '''cmd_concat = [
        "ffmpeg", "-y",
        "-f", "concat", "-safe", "0",
        "-i", concat_list_path,
        "-c", "copy",
        str(output_mp4)
    ]'''

    '''
    cmd_concat_cpu = [
        "ffmpeg", "-y",
        "-f", "concat", "-safe", "0",
        "-i", concat_list_path,
        "-map", "0:v:0",
        "-map", "0:a?",
        "-c:v", "libx264",
        "-preset", "fast",
        "-crf", "23",
        "-c:a", "aac",
        "-movflags", "+faststart",
        str(output_mp4)
    ]
    '''
    cmd_concat_gpu = [
        "ffmpeg", "-y",
        "-f", "concat", "-safe", "0",
        "-i", concat_list_path,
        # map streams
        "-map", "0:v:0",
        "-map", "0:a?",
        # NVIDIA GPU encoding
        "-c:v", "h264_nvenc",
        "-preset", "p4",          # p1 fastest, p7 best quality
        "-rc", "vbr",
        "-cq", "23",               # quality (lower = better)
        "-b:v", "0",
        # audio
        "-c:a", "aac",
        # streaming friendly
        "-movflags", "+faststart",
        str(output_mp4)
    ]

    cmd_concat = cmd_concat_gpu

    logging.info(f"Running FFmpeg concat: {' '.join(cmd_concat)}")
    result = subprocess.run(cmd_concat, capture_output=True, text=True)
    if result.returncode != 0:
        logging.error(f"FFmpeg concat failed: {result.stderr}")
        return jsonify({"error": "Failed to create MP4", "details": result.stderr}), 500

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

    # Get active recordings (running + error)
    active_sources = query_db("""
        SELECT 
            i.name,
            s.status,
            s.status_msg
        FROM schedules s
        JOIN input_sources i ON s.source_id = i.id
        WHERE s.status IN ('running', 'error')
        ORDER BY s.status, i.name
    """)

    # Count summary
    running_count = sum(1 for s in active_sources if s['status'].lower() == 'running')
    error_count = sum(1 for s in active_sources if s['status'].lower() == 'error')

    return jsonify({
        "cpu": cpu,
        "ram": ram,
        "disk_percent": disk_percent,
        "disk_free_gb": round((disk_total - disk_used) / 1024**3, 1),
        "disk_total_gb": round(disk_total / 1024**3, 1),
         "upload_gb": upload_gb,
         "download_gb": download_gb,
        
        # New fields for recording status
        "recording_summary": {
            "running": running_count,
            "error": error_count,
            "total_active": running_count + error_count
        },
        "active_sources": active_sources  # list of {name, status, status_msg}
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
    

    logger.info(" Starting Flask app on http://0.0.0.0:5004")
    try:
        app.run(host="0.0.0.0", port=5004, debug=False, use_reloader=False)
    finally:
        # Close all thread-local connections
        if hasattr(thread_local, "db_conn"):
            thread_local.db_conn.close()