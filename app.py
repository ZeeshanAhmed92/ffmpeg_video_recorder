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
from ffmpeg_supervisor import ffmpeg_supervisor, start_gap_checker, _mark_started, _clear_restart_state

scheduler = BackgroundScheduler(timezone="Asia/Kolkata")
scheduler.start()




app = Flask(__name__)
DB = "app_database.db"

active_recordings = {}
recording_schedules = {}

recording_lock = threading.Lock()


# Recorded segment filename convention: HHMMSS.mp4 (clock time of segment start).
# Seconds-granularity avoids same-minute file collisions on rapid restarts;
# .mp4 is fragmented-MP4 (see start_recording's FFmpeg command).
SEGMENT_EXT = ".mp4"
SEGMENT_RE = re.compile(r"^(\d{6})\.mp4$")
SEGMENT_TIME_FMT = "%H%M%S"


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
    ydl_opts = {
        "format": fmt,
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "noplaylist": True,
        **get_ytdlp_cookie_opts(),
    }
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(watch_url, download=False)
        # DASH fallback — re-request with same HLS-only format
        if info.get("requested_formats"):
            with yt_dlp.YoutubeDL(dict(ydl_opts, format="best[protocol^=m3u8]/best")) as ydl2:
                info = ydl2.extract_info(watch_url, download=False)
        return info.get("url")
    except Exception as e:
        logger.error(f"yt-dlp failed to resolve {watch_url}: {e}")
        return None


def detect_stream_codec(source_url):
    """Detect video codec of a live stream using ffprobe"""
    try:
        result = subprocess.check_output([
            'ffprobe', '-v', 'error',
            '-timeout', '10000000',
            '-select_streams', 'v:0',
            '-show_entries', 'stream=codec_name',
            '-of', 'default=noprint_wrappers=1:nokey=1',
            source_url
        ], timeout=15).decode().strip().lower()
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

def start_recording(schedule_data,multiDay):
    # 1 Same source_id already running → skip
    source_id = schedule_data["source_id"]
    source_url = schedule_data["url"]
    record_folder_name  = schedule_data["record_folder_name"]

    if source_id in active_recordings:
        logger.warning(  f"Recording already running for source_id {source_id}" )
        return
    
    # 2 Same source_url already running → terminate old
    for sid, info in list(active_recordings.items()):
        if info["source_url"] == source_url:
            old_proc = info["process"]
            logger.warning(   f"Duplicate source detected ({source_url}). " f"Terminating old recording (schedule {sid})" )
            try:
                old_proc.terminate()
                old_proc.wait(timeout=5)
            except Exception:
                old_proc.kill()

            del active_recordings[sid]
            break  # only one source should exist     
    
    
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
        codec = detect_stream_codec(source_url)
        aspect_bsf = get_aspect_ratio_bsf(codec)

    #cpu recording command
    cmd = [
        "ffmpeg",
        "-nostdin",
        "-y",
        "-timeout", "10000000", #10 sec timeout
        "-fflags", "+discardcorrupt",
        "-analyzeduration", "2000000",
        "-probesize", "1000000",
        "-i", ingest_url,

        
        
        # Copy streams (no re-encode)
        "-c:v", "copy",
        "-c:a", "copy",

        # Fix display aspect ratio (metadata only, no transcode)
        *aspect_bsf,   # ← correct BSF injected based on codec


        # Hourly fragmented-MP4 segments (playable while writing, self-contained).
        # Filenames use HH:MM:SS so rapid restarts don't overwrite each other.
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
        "%Y%m%d/%H%M%S.mp4",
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
        "%Y%m%d/%H%M%S.mp4",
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
            start_recording,
            CronTrigger(day_of_week=start_day, hour=sh, minute=sm, second=ss),
            args=[re_schedule_data, multi_day],
            id=f"start_{source_id}_{idx}",
            replace_existing=True
        )

        # STOP job
        scheduler.add_job(
            stop_recording,
            CronTrigger(day_of_week=end_day, hour=eh, minute=em, second=es),
            args=[re_schedule_data],
            id=f"stop_{source_id}_{idx}",
            replace_existing=True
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
            start_recording(re_schedule_data, multiDay=multi_day)
        else:
            logger.info("[RE-SCHEDULE] Recording continues | source=%s", source_name)
    else:
        # No active slot → ensure stopped
        if source_id in active_recordings:
            logger.info("[RE-SCHEDULE] Outside slots → stopping | source=%s", source_name)
            stop_recording(re_schedule_data)



def schedule_recording(schedule_data):
    source_id = schedule_data["source_id"]
    schedule = schedule_data["schedule_slots"]

    if isinstance(schedule, str):
        schedule = json.loads(schedule)


    intervals = build_week_intervals(schedule)
    merged = merge_intervals(intervals)

    # 24x7 recording
    if is_full_week(merged):
        logger.info("[SCHEDULER] 24x7 recording started | source=%s", schedule_data["source_name"])
        start_recording(schedule_data,multiDay=True)
        #logger.info("24x7 recording — no stop scheduled")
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
            start_recording,
            CronTrigger(day_of_week=start_day, hour=sh, minute=sm, second=ss),
            args=[schedule_data,multi_day],
            id=f"start_{source_id}_{idx}",
            replace_existing=True
        )

        logger.info("[SCHEDULER] STOP  | source=%s | day=%s | time=%02d:%02d:%02d",schedule_data["source_name"], DAY_NAME[end_day],eh, em, es )
        scheduler.add_job(
            stop_recording,
            CronTrigger(day_of_week=end_day, hour=eh, minute=em, second=es),
            args=[schedule_data],
            id=f"stop_{source_id}_{idx}",
            replace_existing=True
        )

        # immediate start if now is inside interval
        if start <= now_sec < end:
            logger.info("[SCHEDULER] IMMEDIATE START | source=%s (inside active slot)",schedule_data["source_name"])
            start_recording(schedule_data, multiDay=multi_day)


def resume_running_recordings():
    """Load all pending/running schedules and add them to APScheduler. on app startup"""
    execute_db("""
        UPDATE schedules 
        SET status = 'error', status_msg = 'App restarted — will auto-recover'
        WHERE status = 'restarting'
    """)
    
    schedules = query_db("""
        SELECT s.id, s.source_id, s.schedule_slots,
               i.url, i.record_folder_name,i.name AS source_name 
        FROM schedules s
        JOIN input_sources i ON i.id = s.source_id
    """)

    logger.info(f"[STARTUP] Resuming {len(schedules)} schedules...")

    for i, schedule in enumerate(schedules):
        try:
            schedule_recording(schedule)
            logger.info(f"[STARTUP] Scheduled {i+1}/{len(schedules)}: {schedule['source_name']}")
        except Exception as e:
            logger.error(f"[STARTUP] Failed to schedule {schedule['source_name']}: {e}")
            update_recording_status_on_schedule_db(schedule["source_id"], "error", f"Startup error: {e}")
        
        # Stagger every channel by 500ms to avoid FFmpeg/DB/socket storm
        time.sleep(0.5)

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

    # 1️⃣ If playlist / temp file → project directory
    project_path = project_root / filename
    if project_path.exists():
        return send_from_directory(project_path.parent, project_path.name)

    # 2️⃣ Else → real recordings folder
    recording_path = recording_root / filename
    if recording_path.exists():
        return send_from_directory(recording_path.parent, recording_path.name)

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
    """Generate 1-hour max continuous recording slots for given source/date."""
    logging.info("=== /api/recording_slots called ===")

    recording_folder = get_setting("recording_folder", "/mnt/RECORD")
    source_filter = request.args.get("source")
    date_filter = request.args.get("date")
    user_session_id = request.args.get("session_id")

    if not source_filter or not date_filter:
        return jsonify({"error": "Missing source or date"}), 400

    folder_date = _to_folder_date(date_filter)
    date_folder = os.path.join(recording_folder, source_filter, folder_date)
    if not os.path.exists(date_folder):
        return jsonify({"error": "Date folder not found"}), 404

    all_segment_files = [f for f in os.listdir(date_folder) if f.endswith(SEGMENT_EXT)]
    if not all_segment_files:
        logging.info("No segment files found")
        return jsonify([])

    parsed_files = []
    HOUR_SECS = 3600

    for f in all_segment_files:
        m = SEGMENT_RE.match(f)
        if not m:
            continue
        time_str = m.group(1)
        try:
            t = datetime.strptime(time_str, SEGMENT_TIME_FMT)
            seconds = t.hour * 3600 + t.minute * 60 + t.second
            # Use file mtime as actual end-time proxy (reflects when recording stopped)
            try:
                mtime = os.path.getmtime(os.path.join(date_folder, f))
                mtime_dt = datetime.fromtimestamp(mtime)
                if mtime_dt.strftime("%Y%m%d") == folder_date:
                    mtime_sec = mtime_dt.hour * 3600 + mtime_dt.minute * 60 + mtime_dt.second
                    mtime_dur = max(0, min(mtime_sec - seconds, HOUR_SECS))
                else:
                    mtime_dur = HOUR_SECS
            except OSError:
                mtime_dur = HOUR_SECS
            parsed_files.append((f, 0, HOUR_SECS, seconds, mtime_dur))
        except ValueError:
            continue

    if not parsed_files:
        logging.info("No valid parsed files")
        return jsonify([])

    # Sort by start time (seconds)
    parsed_files.sort(key=lambda x: x[3])

    # Compute effective end for each file.
    # Priority: 1) next file's start time, 2) mtime-based actual end, 3) configured duration
    # Always cap at the next hour boundary — hourly rotation guarantees a cut there.
    GAP_THRESHOLD = 60        # 1 min gap breaks continuity
    now = datetime.now()
    is_today = (now.strftime("%Y%m%d") == folder_date)
    now_sec_in_day = now.hour * 3600 + now.minute * 60 + now.second
    file_data = []
    last_idx = len(parsed_files) - 1
    for i, (fname, session_id, duration, start_sec, mtime_dur) in enumerate(parsed_files):
        # mtime-based end is more accurate than start + chunk_duration
        mtime_end = start_sec + mtime_dur if mtime_dur > 30 else start_sec + duration
        # Cap at next hour boundary (e.g. file starting at 23:00 caps at 86400 = midnight)
        next_hour = ((start_sec // 3600) + 1) * 3600
        mtime_end = min(mtime_end, next_hour)
        # The latest file on today's date is still being written; mtime lags behind
        # real time. Extend its end to "now" so the live chunk is always visible.
        if i == last_idx and is_today:
            mtime_end = max(mtime_end, min(now_sec_in_day, next_hour))
        if i + 1 < len(parsed_files):
            next_start = parsed_files[i + 1][3]
            # Only use next file's start if it's within the same clock-hour.
            # If the next file starts AFTER the hour boundary (e.g. 4:00:08 when
            # next_hour=4:00:00), cap at next_hour so the slot doesn't pull in
            # the next hour's full recording.
            if next_start < mtime_end + GAP_THRESHOLD and next_start <= next_hour:
                eff_end = next_start
            else:
                eff_end = mtime_end
        else:
            eff_end = mtime_end
        file_data.append((fname, session_id, duration, start_sec, eff_end))

    # --- Merge tiny boundary clips into the preceding slot ---
    # FFmpeg cuts HLS segments at the nearest keyframe BEFORE the target duration,
    # leaving a short orphan file (e.g. 1:59:56 → 2:00:00, only 4 seconds) right
    # before each hour rotation. Fold these into the previous slot.
    MIN_CLIP_SEC = 60
    merged = []
    for entry in file_data:
        _, _, _, start_sec, eff_end = entry
        if eff_end - start_sec < MIN_CLIP_SEC and merged:
            # Extend the previous slot's end to absorb this tiny clip
            pf, ps, pd, pstart, pend = merged[-1]
            merged[-1] = (pf, ps, pd, pstart, max(pend, eff_end))
        else:
            merged.append(entry)
    file_data = merged

    # --- One slot per file ---
    result = []
    for fname, session_id, duration, start_sec, eff_end in file_data:
        result.append({
            "from_sec": start_sec,
            "to_sec":   eff_end,
            "source":   source_filter,
            "date":     date_filter,
        })

    logging.info(f"Generated {len(result)} slots for {source_filter} {date_filter}")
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


def resegment_for_playback(date_folder, filtered_files, user_folder, user_session_id):
    """
    Concat multiple hourly segments and re-mux into 10-second HLS chunks for the
    player. Audio is re-encoded (cheap) because fmp4 AAC lacks ADTS extradata
    needed for the MPEG-TS muxer; video is stream-copied (no quality loss).

    Runs ffmpeg in the background and returns as soon as the playlist has the
    first few chunks ready — the player starts playback while ffmpeg keeps
    appending. Returns (m3u8_path, from_time_str, to_time_str).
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

    # Per-call seed so each slot click yields fresh URLs — otherwise the browser
    # and hls.js cache slot N's chunks and replay them when slot N+1 is picked.
    seed = f"{int(time.time()*1000):x}"
    seg_pattern = str(user_folder / f"{user_session_id}_{seed}_%04d.ts")
    output_m3u8 = user_folder / f"{user_session_id}_{seed}_playlist.m3u8"

    concat_file = user_folder / f"{user_session_id}_{seed}_concat.txt"
    with open(concat_file, 'w') as cf:
        for p in full_paths:
            cf.write(f"file '{p}'\n")

    cmd = [
        'ffmpeg', '-y',
        '-f', 'concat', '-safe', '0',
        '-i', str(concat_file),
        '-c:v', 'copy',
        '-c:a', 'aac', '-b:a', '128k',
        '-f', 'hls',
        '-hls_time', '10',
        '-hls_list_size', '0',
        '-hls_flags', 'temp_file',
        '-hls_segment_filename', seg_pattern,
        str(output_m3u8),
    ]

    t0 = time.time()
    subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    # Wait only until the playlist exists and has a couple of segments — ffmpeg
    # keeps appending in the background; the player picks up new chunks as the
    # playlist updates.
    READY_CHUNKS = 2
    STARTUP_TIMEOUT = 30.0
    while time.time() - t0 < STARTUP_TIMEOUT:
        if output_m3u8.exists():
            try:
                with open(output_m3u8) as pf:
                    content = pf.read()
                if content.count('#EXTINF:') >= READY_CHUNKS:
                    break
            except OSError:
                pass
        time.sleep(0.1)
    logger.info(
        f"Re-segment ready in {time.time()-t0:.2f}s "
        f"({len(sorted_files)} input file(s); ffmpeg continues in background)"
    )

    return output_m3u8, from_time, to_time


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

    # Fast path: a slot maps 1:1 to a recorded file, so the common case is a
    # single MP4. Stream it directly — browsers play our fragmented MP4 natively
    # via Range requests, no ffmpeg work needed.
    if len(filtered_files) == 1:
        fname = filtered_files[0]
        m = SEGMENT_RE.match(fname)
        from_time = datetime.strptime(m.group(1), SEGMENT_TIME_FMT).strftime('%H:%M:%S') if m else None
        try:
            to_time = datetime.fromtimestamp(
                os.path.getmtime(os.path.join(date_folder, fname))
            ).strftime('%H:%M:%S')
        except OSError:
            to_time = None
        rel_mp4 = Path(date_folder, fname).relative_to(Path(recording_folder)).as_posix()
        return jsonify([{
            "playlist_url": f"/recordings_rout/{rel_mp4}",
            "from_time": from_time,
            "to_time": to_time,
            "transcode": False,
            "type": "video/mp4",
        }])

    # Multi-file slot: concat + progressive HLS (ffmpeg keeps appending in the
    # background; we return as soon as the first couple of chunks exist).
    try:
        output_m3u8, from_time, to_time = resegment_for_playback(
            date_folder, filtered_files, user_folder, user_session_id
        )
    except Exception as e:
        logging.error(f"Failed to re-segment for playback: {e}")
        return jsonify({"error": "Failed to generate playlist"}), 500

    logging.info(f"Generated playlist: {output_m3u8}")

    project_root = Path.cwd()
    rel_m3u8 = Path(output_m3u8).relative_to(project_root).as_posix()
    playlist_url = f"/recordings_rout/{rel_m3u8}"

    result = [{
        "playlist_url": playlist_url,
        "from_time": from_time,
        "to_time": to_time,
        "transcode": False,
        "type": "application/x-mpegURL",
    }]

    return jsonify(result)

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