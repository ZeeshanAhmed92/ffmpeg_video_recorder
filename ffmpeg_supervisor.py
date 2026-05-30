"""
ffmpeg_supervisor.py — drop-in replacement for the supervisor block in app.py

Changes from previous version:
  1. Exponential backoff on restarts (10s → 20s → 40s … cap 600s)
  2. Cooldown resets after a sustained healthy run (5 min) — channel not penalised forever
  3. Schedule gap checker runs every 60s — restarts any channel that SHOULD be recording
     but isn't (covers missed starts, app restarts, or silent FFmpeg deaths)
"""

from __future__ import annotations

import os
import glob
import subprocess
import time
import threading
import logging
from datetime import datetime

logger = logging.getLogger(__name__)

# ── Shared state (add these near active_recordings at module level) ─────────
# recording_schedules: source_id → (schedule_data, multiDay)
# Populated inside start_recording() — see patch below.
recording_schedules = {}


# ── Retry config ─────────────────────────────────────────────────────────────
# Flat, fixed intervals — no exponential ramp.  A stream that comes back after
# any outage (however long) is caught within this window on the very next
# gap-checker tick.

# YouTube / HTTP / RTSP: 10 s.  yt-dlp itself takes 2-5 s per resolution
# attempt, so this gives ~6 checks/min without hammering remote APIs.
NON_UDP_RETRY_INTERVAL_SEC = 10

# UDP multicast: 5 s — cheap local-network probe, no IP-ban risk.
UDP_RETRY_INTERVAL_SEC = 5

HEALTHY_RUN_SEC = 300   # 5 min of healthy uptime resets the failure counter


def _is_udp_source(schedule_data: dict) -> bool:
    url = (schedule_data.get("url") or "").strip().lower()
    return url.startswith("udp://")

# Mtime-stall watchdog: a UDP source going dark no longer kills ffmpeg via
# -timeout (we dropped that flag), so the supervisor watches the live HLS
# folder's write activity as a liveness signal. With 600s HLS segments,
# live.m3u8 only updates every 10 minutes, so we primarily watch the in-progress
# seg_*.ts.tmp file — ffmpeg writes to it continuously as stream data arrives.
STALL_KILL_SEC      = 25


def _is_output_stalled(output_dir: str, info: dict) -> bool:
    """True if ffmpeg has stopped writing live output for STALL_KILL_SEC seconds.

    Primary signal: seg_*.ts.tmp (in-progress segment) — mtime updates every
    write as stream data arrives, regardless of segment duration.
    Secondary signal: seg_*.ts files directly — covers cases where the snap
    ffmpeg ignores the +temp_file flag and writes straight to .ts.
    Fallback: live.m3u8 — updated when a segment completes."""
    live_dir = os.path.join(output_dir, "live")
    now = time.time()
    started_at = info.get("started_at", now)

    # Check in-progress .tmp segment (most responsive signal).
    try:
        tmps = glob.glob(os.path.join(live_dir, "seg_*.ts.tmp"))
        if tmps:
            tmp_mt = max(os.path.getmtime(f) for f in tmps)
            if tmp_mt > started_at:
                return (now - tmp_mt) > STALL_KILL_SEC
    except OSError:
        pass

    # Check .ts segment files directly (snap ffmpeg writes straight to .ts
    # without creating a .tmp, so mtime on the active segment is the liveness signal).
    try:
        segs = glob.glob(os.path.join(live_dir, "seg_*.ts"))
        if segs:
            seg_mt = max(os.path.getmtime(f) for f in segs)
            if seg_mt > started_at:
                return (now - seg_mt) > STALL_KILL_SEC
    except OSError:
        pass

    # Fall back to m3u8 playlist mtime (updated on each segment completion).
    m3u8 = os.path.join(live_dir, "live.m3u8")
    try:
        mt = os.path.getmtime(m3u8)
    except OSError:
        return (now - started_at) > STALL_KILL_SEC
    if mt <= started_at:
        return (now - started_at) > STALL_KILL_SEC
    return (now - mt) > STALL_KILL_SEC


# ── Per-source restart state ─────────────────────────────────────────────────
# {source_id: {"count": int, "next_retry_at": float, "started_at": float}}
_restart_state: dict = {}


def _record_crash(source_id: str, is_udp: bool = False) -> tuple[int, float]:
    """
    Register a crash, apply backoff, return (attempt_number, next_retry_at).
    Also checks whether the process ran long enough to reset the counter.

    Sources retry indefinitely while inside an active schedule slot — the
    schedule itself is the only stop condition. All protocols use a flat
    fixed retry interval (UDP_RETRY_INTERVAL_SEC / NON_UDP_RETRY_INTERVAL_SEC).
    """
    now = time.time()
    state = _restart_state.get(source_id, {"count": 0, "next_retry_at": 0, "started_at": now})

    # If the previous run was healthy for long enough, forgive past failures
    uptime = now - state.get("started_at", now)
    if uptime >= HEALTHY_RUN_SEC:
        logger.info("[SUPERVISOR] %s ran for %.0fs — resetting failure counter", source_id, uptime)
        state["count"] = 0

    delay          = UDP_RETRY_INTERVAL_SEC if is_udp else NON_UDP_RETRY_INTERVAL_SEC
    next_retry_at  = now + delay
    state["count"] += 1
    state["next_retry_at"] = next_retry_at
    _restart_state[source_id] = state

    logger.warning(
        "[SUPERVISOR] %s retry #%d in %.0fs (next attempt at %s)",
        source_id, state["count"], delay,
        datetime.fromtimestamp(next_retry_at).strftime("%H:%M:%S"),
    )
    return state["count"], next_retry_at


def _mark_started(source_id: str):
    """Call this right after a successful start_recording() to record start time."""
    state = _restart_state.get(source_id, {"count": 0, "next_retry_at": 0})
    state["started_at"] = time.time()
    _restart_state[source_id] = state


def _clear_restart_state(source_id: str):
    """Clean stop — wipe all failure history."""
    _restart_state.pop(source_id, None)


# ── Schedule gap checker ─────────────────────────────────────────────────────

def _should_be_recording_now(schedule_data: dict) -> tuple[bool, bool]:
    """
    Re-evaluate whether this source should be recording right now.
    Returns (should_record, multi_day).
    Reuses the same interval logic already in app.py.
    """
    import json
    from app import (
        build_week_intervals, merge_intervals,
        is_full_week, now_week_seconds,
        SECONDS_IN_DAY, DAY_NAME,
    )

    schedule = schedule_data.get("schedule_slots", {})
    if isinstance(schedule, str):
        schedule = json.loads(schedule)

    if not schedule:
        return False, False

    intervals = build_week_intervals(schedule)
    merged    = merge_intervals(intervals)

    if not merged:
        return False, False

    if is_full_week(merged):
        return True, True  # 24×7

    now_sec = now_week_seconds()
    for start, end in merged:
        if start <= now_sec < end:
            start_day = (start // SECONDS_IN_DAY) % 7
            end_day   = (end   // SECONDS_IN_DAY) % 7
            multi_day = start_day != end_day
            return True, multi_day

    return False, False


def _gap_checker(active_recordings, recording_schedules, recording_lock,
                 start_recording_fn, update_status_fn):
    """
    Runs every 60 s. For every known schedule, checks:
      - Is it supposed to be recording right now?
      - Is it actually recording?
    If the answer is "yes / no" — restart it.
    """
    while True:
        time.sleep(5)
        logger.debug("[GAP-CHECK] Running schedule gap check ...")

        # Snapshot so we don't hold the lock while doing I/O
        with recording_lock:
            currently_active = set(active_recordings.keys())

        for source_id, (sched_data, _) in list(recording_schedules.items()):
            try:
                should_record, multi_day = _should_be_recording_now(sched_data)

                if not should_record:
                    continue  # not in an active slot — nothing to do

                if source_id in currently_active:
                    continue  # already running — fine

                is_udp = _is_udp_source(sched_data)

                state      = _restart_state.get(source_id, {})
                retry_at   = state.get("next_retry_at", 0)

                if time.time() < retry_at:
                    remaining = retry_at - time.time()
                    logger.debug(
                        "[GAP-CHECK] %s gap detected but in backoff cooldown (%.0fs left)",
                        source_id, remaining,
                    )
                    continue

                logger.warning(
                    "[GAP-CHECK] %s SHOULD be recording but is NOT — restarting now",
                    source_id,
                )
                update_status_fn(source_id, "restarting", "Gap detected — auto-restart")

                try:
                    started = start_recording_fn(sched_data, multi_day)
                except Exception as exc:
                    logger.error("[GAP-CHECK] Restart failed for %s: %s", source_id, exc)
                    update_status_fn(source_id, "error", f"Gap-restart failed: {exc}")
                    _record_crash(source_id, is_udp=is_udp)
                    continue
                # start_recording returns True if the source is recording (or
                # a concurrent start is in flight). False means a real failure
                # — yt-dlp returned None, folder couldn't be created, Popen
                # bailed silently. Apply backoff so we don't hammer every 5 s.
                if started:
                    _mark_started(source_id)
                else:
                    if is_udp:
                        logger.info(
                            "[GAP-CHECK] %s UDP start failed — will retry in %ds",
                            source_id, UDP_RETRY_INTERVAL_SEC,
                        )
                    else:
                        logger.warning(
                            "[GAP-CHECK] %s start_recording reported failure — "
                            "backoff applies",
                            source_id,
                        )
                    _record_crash(source_id, is_udp=is_udp)

            except Exception as exc:
                logger.error("[GAP-CHECK] Unexpected error for %s: %s", source_id, exc)


# ── Main supervisor loop ─────────────────────────────────────────────────────

def ffmpeg_supervisor(active_recordings, recording_schedules, recording_lock,
                      start_recording_fn, update_status_fn):
    """
    Replaces the inline ffmpeg_supervisor() in app.py.

    Call it as a daemon thread:
        t = threading.Thread(
                target=ffmpeg_supervisor,
                args=(active_recordings, recording_schedules, recording_lock,
                      start_recording, update_recording_status_on_schedule_db),
                daemon=True,
            )
        t.start()

    Also start the gap checker thread:
        g = threading.Thread(
                target=start_gap_checker,
                args=(active_recordings, recording_schedules, recording_lock,
                      start_recording, update_recording_status_on_schedule_db),
                daemon=True,
            )
        g.start()
    """
    while True:
        time.sleep(5)

        for source_id, info in list(active_recordings.items()):
            proc       = info["process"]
            output_dir = info["output_dir"]

            if proc.poll() is None:
                # Process alive — check the mtime-stall watchdog for silent
                # deaths (UDP source goes dark; ffmpeg sits waiting forever
                # because we removed -timeout for UDP).
                if _is_output_stalled(output_dir, info):
                    logger.warning(
                        "[SUPERVISOR] %s output stalled > %ds — killing for restart",
                        source_id, STALL_KILL_SEC,
                    )
                    try:
                        # SIGTERM first: ffmpeg catches it and writes the moov
                        # atom for the current segment before exiting, making
                        # the file playable.  SIGKILL is the fallback if ffmpeg
                        # doesn't exit within 5 s (e.g. stuck in a syscall).
                        proc.terminate()
                        try:
                            proc.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                    except Exception as exc:
                        logger.error("[SUPERVISOR] kill failed for %s: %s", source_id, exc)
                continue  # will be picked up on next poll once proc exits

            # ── Process exited ───────────────────────────────────────────────
            exit_code = proc.returncode

            # If a yt-dlp sidecar was paired with this ffmpeg (YouTube source),
            # terminate it now so it doesn't survive its parent. The next
            # restart will spawn a fresh pair.
            yt_proc = info.get("ytdlp_process")
            if yt_proc is not None and yt_proc.poll() is None:
                try:
                    yt_proc.terminate()
                    yt_proc.wait(timeout=5)
                except Exception:
                    try: yt_proc.kill()
                    except Exception: pass

            with recording_lock:
                active_recordings.pop(source_id, None)

            try:
                from app import _remove_pid
                _remove_pid(source_id)
            except Exception:
                pass

            # exit 0 or 255 (SIGTERM from stop_recording) = intentional stop
            if exit_code in (0, -15, 255):
                logger.info("[SUPERVISOR] %s stopped cleanly (code %d)", source_id, exit_code)
                update_status_fn(source_id, "completed", "Recording stopped normally", pid=0)
                _clear_restart_state(source_id)
                continue

            # ── Unexpected crash ─────────────────────────────────────────────
            sched_entry = recording_schedules.get(source_id)
            schedule_data_for_check = sched_entry[0] if sched_entry else {}
            is_udp = _is_udp_source(schedule_data_for_check)

            attempt, next_retry_at = _record_crash(source_id, is_udp=is_udp)

            # Retry indefinitely while the source is inside its scheduled
            # slot — the schedule itself (checked in _delayed_restart) is the
            # only stop condition. This avoids the old give-up behaviour that
            # silently blacked-out 24/7 sources for an hour after 8 crashes.

            if not sched_entry:
                logger.warning("[SUPERVISOR] %s crashed but no schedule data — cannot restart", source_id)
                update_status_fn(source_id, "error", f"Crashed (code {exit_code}), no restart data", pid=0)
                continue

            schedule_data, multi_day = sched_entry

            # Check the schedule: if we're outside a recording slot, don't restart
            should_record, multi_day_now = _should_be_recording_now(schedule_data)
            if not should_record:
                logger.info(
                    "[SUPERVISOR] %s crashed but outside schedule slot — not restarting",
                    source_id,
                )
                update_status_fn(source_id, "completed", "Crashed outside schedule window", pid=0)
                _clear_restart_state(source_id)
                continue

            delay = next_retry_at - time.time()
            update_status_fn(
                source_id, "restarting",
                f"Crashed (code {exit_code}) — retry #{attempt} in {delay:.0f}s",
                pid=0,
            )

            # Spawn a one-shot timer thread so the supervisor loop isn't blocked
            def _delayed_restart(sid, sdata, mday, retry_at):
                wait = max(0.0, retry_at - time.time())
                logger.info("[SUPERVISOR] %s waiting %.0fs before restart ...", sid, wait)
                time.sleep(wait)

                # Re-check schedule at restart time (slot may have ended during backoff)
                ok, mday2 = _should_be_recording_now(sdata)
                if not ok:
                    logger.info("[SUPERVISOR] %s slot ended during backoff — skip restart", sid)
                    update_status_fn(sid, "completed", "Slot ended during backoff delay", pid=0)
                    _clear_restart_state(sid)
                    return

                if sid in active_recordings:
                    logger.info("[SUPERVISOR] %s already recording by the time retry fired", sid)
                    existing_pid = active_recordings[sid]["process"].pid
                    update_status_fn(sid, "running", "Already recording (restarted by gap-checker)", pid=existing_pid)
                    return

                logger.warning("[SUPERVISOR] %s restarting now (attempt #%d)", sid, attempt)
                try:
                    started = start_recording_fn(sdata, mday2)
                except Exception as exc:
                    logger.error("[SUPERVISOR] Restart failed for %s: %s", sid, exc)
                    update_status_fn(sid, "error", f"Restart failed: {exc}", pid=0)
                    _record_crash(sid, is_udp=_is_udp_source(sdata))
                    return
                # start_recording returns True iff the source is recording (or
                # a concurrent start is in flight). False = honest failure.
                if started:
                    _mark_started(sid)
                else:
                    if _is_udp_source(sdata):
                        logger.info(
                            "[SUPERVISOR] %s UDP start failed — retry in %ds",
                            sid, UDP_RETRY_INTERVAL_SEC,
                        )
                    else:
                        logger.warning(
                            "[SUPERVISOR] %s start_recording reported failure — "
                            "backoff applies",
                            sid,
                        )
                    _record_crash(sid, is_udp=_is_udp_source(sdata))

            threading.Thread(
                target=_delayed_restart,
                args=(source_id, schedule_data, multi_day, next_retry_at),
                daemon=True,
            ).start()


def start_gap_checker(active_recordings, recording_schedules, recording_lock,
                      start_recording_fn, update_status_fn):
    """Entry point for the gap-checker daemon thread."""
    _gap_checker(active_recordings, recording_schedules, recording_lock,
                 start_recording_fn, update_status_fn)