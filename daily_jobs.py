# daily_jobs.py
import os
import shutil
import time
import logging
from pathlib import Path
from datetime import datetime, timedelta
from apscheduler.triggers.cron import CronTrigger

# These will be imported from main app at runtime
get_setting = None
query_db = None
scheduler = None

logger = logging.getLogger(__name__)

def get_disk_usage_percent(path):
    total, used, free = shutil.disk_usage(path)
    return round((used / total) * 100, 2)

def cleanup_old_playlists(base_folder):
    logger.info("=== CLEANING OLD PLAYLIST FILES ===")

    today = datetime.now().date()

    for source in os.listdir(base_folder):
        source_path = os.path.join(base_folder, source)
        if not os.path.isdir(source_path):
            continue

        for fname in os.listdir(source_path):
            if not fname.endswith("_playlist.m3u8"):
                continue

            fpath = os.path.join(source_path, fname)

            try:
                mtime = datetime.fromtimestamp(os.path.getmtime(fpath)).date()

                # Delete if not modified today
                if mtime != today:
                    os.remove(fpath)
                    logger.info(f"[PLAYLIST REMOVED] {fpath}")
            except Exception as e:
                logger.warning(f"Could not remove playlist {fpath}: {e}")


def delete_old_recordings(base_folder, keep_days=1):
    """Delete date folders older than keep_days across all sources.
    keep_days=1 means keep only today (and any partial yesterday that
    rolled over at midnight). This prevents unbounded accumulation."""
    cutoff = datetime.now() - timedelta(days=keep_days)
    deleted = 0
    for source in os.listdir(base_folder):
        source_path = os.path.join(base_folder, source)
        if not os.path.isdir(source_path) or source == "live":
            continue
        for d in os.listdir(source_path):
            folder_path = os.path.join(source_path, d)
            if not os.path.isdir(folder_path):
                continue
            try:
                folder_date = datetime.strptime(d, "%Y%m%d")
            except ValueError:
                continue
            if folder_date < cutoff:
                try:
                    shutil.rmtree(folder_path)
                    logger.info(f"[OLD RECORDING DELETED] {folder_path}")
                    deleted += 1
                except Exception as e:
                    logger.error(f"Failed to delete {folder_path}: {e}")
    if deleted:
        logger.info(f"Deleted {deleted} old recording folder(s) (keep_days={keep_days})")


def recycle_until_disk_ok(base_folder, max_percent=85):
    logger.info("=== DISK-BASED RECORDING RECYCLE STARTED ===")

    if not os.path.exists(base_folder):
        logger.error(f"Base folder not found: {base_folder}")
        return

    current_usage = get_disk_usage_percent(base_folder)
    logger.info(f"Current disk usage: {current_usage}%")

    if current_usage <= max_percent:
        logger.info("Disk usage within limit. No recycling needed.")
        return

    # Collect ALL date folders across ALL sources
    date_folders = []

    for source in os.listdir(base_folder):
        source_path = os.path.join(base_folder, source)
        if not os.path.isdir(source_path):
            continue

        for d in os.listdir(source_path):
            folder_path = os.path.join(source_path, d)
            if not os.path.isdir(folder_path):
                continue
            try:
                folder_date = datetime.strptime(d, "%Y%m%d")
                date_folders.append((folder_date, folder_path))
            except ValueError:
                continue

    # Oldest first
    date_folders.sort(key=lambda x: x[0])

    if not date_folders:
        logger.warning("No date folders found for recycling.")
        return

    # Never delete today's or yesterday's folders — active ffmpeg writers
    # have their live/ directories under these paths. Deleting them mid-write
    # causes ffmpeg to crash and triggers the supervisor backoff loop.
    today_str = datetime.now().strftime("%Y%m%d")
    yesterday_str = (datetime.now() - timedelta(days=1)).strftime("%Y%m%d")
    protected = {today_str, yesterday_str}

    for folder_date, folder_path in date_folders:
        if current_usage <= max_percent:
            break

        folder_name = os.path.basename(folder_path)
        if folder_name in protected:
            logger.info(f"[RECYCLER] Skipping protected folder {folder_path} (active recording window)")
            continue

        try:
            shutil.rmtree(folder_path)
            logger.info(f"[RECYCLED] Deleted {folder_path}")
        except Exception as e:
            logger.error(f"Failed to delete {folder_path}: {e}")
            continue

        # Recalculate disk usage after deletion
        current_usage = get_disk_usage_percent(base_folder)
        logger.info(f"Disk usage after cleanup: {current_usage}%")

    if current_usage > max_percent:
        logger.critical(
            f"Cleanup finished but disk still above limit: {current_usage}% "
            f"— only today/yesterday folders remain (protected). Free space manually."
        )
    else:
        logger.info(
            f"Disk usage successfully reduced to {current_usage}%"
        )

def daily_job():
    global get_setting, query_db
    logger.info("========== DAILY JOB STARTED ==========")

    if get_setting is None or query_db is None:
        logger.error("get_setting or query_db not initialized in daily_jobs!")
        return

    base_folder = get_setting("recording_folder", "/mnt/RECORD")
    tomorrow_str = (datetime.now().date() + timedelta(days=1)).strftime("%Y%m%d")


    # === Part 2: Delete user session folders older than 1 hour ===
    USER_DATA_ROOT = Path.cwd() / "user_data"
    if USER_DATA_ROOT.exists():
        current_time = time.time()
        for folder in list(USER_DATA_ROOT.iterdir()):
            if folder.is_dir():
                try:
                    mtime = folder.stat().st_mtime
                    if current_time - mtime > 3600:  # 1 hour
                        shutil.rmtree(folder)
                        logger.info(f"Deleted old session folder: {folder.name}")
                except Exception as e:
                    logger.warning(f"Could not delete {folder}: {e}")

    # === Part 3: Delete recordings older than 1 day (no accumulation) ===
    delete_old_recordings(base_folder, keep_days=1)

    # === Part 4: Emergency disk recycle if still above 85% ===
    recycle_until_disk_ok(base_folder, max_percent=85)
    cleanup_old_playlists(base_folder)


def setup_daily_jobs(main_get_setting, main_query_db, main_scheduler):
    """Call this from main app to inject dependencies and schedule jobs"""
    global get_setting, query_db, scheduler
    get_setting = main_get_setting
    query_db = main_query_db
    scheduler = main_scheduler

    #daily_job()

    # Schedule the job twice daily: 5 AM and 10 PM
    scheduler.add_job(
        daily_job,
        trigger=CronTrigger(hour=5, minute=0),
        id='daily_job_5am',
        name='Daily Job - 5 AM',
        replace_existing=True
    )
    scheduler.add_job(
        daily_job,
        trigger=CronTrigger(hour=22, minute=30),
        id='daily_job_10pm',
        name='Daily Job - 10 PM',
        replace_existing=True
    )
    logger.info("Daily jobs scheduled at 5:00 AM and 10:30 PM")