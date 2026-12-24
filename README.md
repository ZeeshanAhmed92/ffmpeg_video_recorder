<div align="center">

# 🎥 FFDash: 24/7 Multi-Channel Live TV Recorder

**A self-healing broadcast recording platform that schedules, records, archives and plays back hundreds of live TV streams, and feeds the audio to AI transcription.**

![Python](https://img.shields.io/badge/Python-3.12-3776AB?style=flat-square&logo=python&logoColor=white)
![Flask](https://img.shields.io/badge/Flask-Dashboard-000000?style=flat-square&logo=flask&logoColor=white)
![FFmpeg](https://img.shields.io/badge/FFmpeg-HLS%20%2B%20MP4-007808?style=flat-square&logo=ffmpeg&logoColor=white)
![yt-dlp](https://img.shields.io/badge/yt--dlp-YouTube%20Live-FF0000?style=flat-square&logo=youtube&logoColor=white)
![APScheduler](https://img.shields.io/badge/APScheduler-cron-blue?style=flat-square)
![SQLite](https://img.shields.io/badge/SQLite-003B57?style=flat-square&logo=sqlite&logoColor=white)
![Video.js](https://img.shields.io/badge/Video.js-player-F7DF1E?style=flat-square)

</div>

---

## 📌 Overview

Media monitoring runs on reliable recordings: if a stream drops at 3 AM, that hour is lost forever. **FFDash** records live TV around the clock from **UDP multicast, RTSP, HTTP and YouTube Live**, writes **hourly MP4 archives** plus a rolling **live HLS** stream, and restarts any recorder that crashes or goes silent. A web dashboard manages sources, weekly schedules, playback, clip export and settings.

**In production:** 200+ TV channels, 120+ recording at the same time, on a single server with 15 TB of storage.

## ✨ Highlights

- 🛡️ **Self-healing supervisor**: checks every FFmpeg process every 0.5 s; restarts crashes with exponential backoff (2 s → 120 s) and kills streams that stall (no new segment for 25 s)
- 🔁 **Gap checker**: every 5 s, restarts any source that should be recording but isn't
- 💾 **Two outputs from one read**: hourly fast-start MP4 archives (`<source>/<YYYYMMDD>/HHMM.mp4`) and a 1-hour rolling live HLS window, using `-c copy` with no re-encoding, so many channels fit on one machine
- ⏱️ **Clock-accurate hours**: recordings start 30 s before each slot so every hour boundary is cut cleanly; pre-roll files are cleaned up automatically
- 📺 **YouTube Live support**: a yt-dlp sidecar pipes the stream into FFmpeg and handles CDN URLs, the n-challenge and cookie-based Premium (ad-free) playback
- 🎞️ **Smart playback**: an hour-timeline UI (green = recorded, red = gap, striped = live) seeks across archive files and switches to live HLS for the current hour
- ✂️ **Clip export**: trims and joins segments, then transcodes to MP4 on the GPU with `h264_nvenc`
- 🧹 **Disk management**: daily jobs create date folders, clear old sessions and recycle the oldest recordings when the disk passes 85%

## 🏗️ Architecture

```text
 Sources (UDP · RTSP · HTTP · YouTube via yt-dlp)
        │
        ▼
 APScheduler (weekly slots, 30 s pre-roll) ──► FFmpeg recorder (one per source)
        │                                         ├─► HHMM.mp4 hourly archive
        │                                         └─► live/ HLS (2 s segments, 1 h window)
        ▼
 Supervisor (0.5 s health + stall watchdog, backoff restart)  ·  Gap checker (5 s)
        │
        ▼
 Flask API + dashboard ─► sources · schedules · playback (Video.js) · clip export · settings
        │
        ▼
 Audio ─► AI transcription pipeline
```

| Module | Role |
|---|---|
| `app.py` | Flask app, REST API, scheduling, start/stop recording |
| `ffmpeg_supervisor.py` | Health monitoring, stall detection and crash restarts with backoff |
| `daily_jobs.py` | Date folders, session cleanup, disk recycling |
| `transcoding_job.py` | Background MPEG-2 → H.264 transcoder |
| `init_db.py` | SQLite schema (sources, schedules, settings) |
| `templates/`, `static/` | Single-page dashboard (Video.js, noUiSlider schedule picker) |

## 🚀 Getting Started

```bash
# System dependencies
sudo apt install -y ffmpeg nodejs        # Node.js ≥ 20 is needed for YouTube sources

# Python dependencies
pip install -r requirements.txt

# Run (creates the database on first start), listens on :5004
python3 app.py

# Production mode: daily-rotating logs
FLASK_ENV=production python3 app.py
```

If UDP multicast sources don't connect, route multicast to your network interface:

```bash
sudo ip route add 224.0.0.0/4 dev <interface>
```

YouTube cookie and Premium setup is covered in [`YOUTUBE_COOKIES_SETUP.md`](YOUTUBE_COOKIES_SETUP.md).

<details>
<summary><b>🖥️ Building FFmpeg with NVIDIA GPU (NVENC/CUDA) support on Ubuntu</b></summary>

```bash
# Build dependencies
sudo apt update
sudo apt install -y build-essential pkg-config yasm nasm cmake git \
    libx264-dev libx265-dev libvpx-dev libfdk-aac-dev libfreetype6-dev \
    libmp3lame-dev libopus-dev libass-dev libdrm-dev libharfbuzz-dev libfontconfig1-dev

# NVIDIA driver
sudo apt install nvidia-driver-570
nvidia-smi

# NVENC headers (if /usr/local/include/ffnvcodec/nvEncodeAPI.h is missing)
git clone https://github.com/FFmpeg/nv-codec-headers.git
cd nv-codec-headers && make && sudo make install && sudo ldconfig && cd ..

# Build FFmpeg
git clone https://git.ffmpeg.org/ffmpeg.git && cd ffmpeg
./configure --prefix=/usr/local --enable-gpl --enable-nonfree \
    --enable-libx264 --enable-libx265 --enable-libvpx --enable-libfdk-aac \
    --enable-libfreetype --enable-libmp3lame --enable-libopus --enable-libass \
    --enable-ffplay --enable-nvenc --enable-cuda --enable-cuvid \
    --enable-libdrm --enable-libharfbuzz
make -j"$(nproc)" && sudo make install

# Verify
ffmpeg -encoders | grep nvenc
```

</details>

## 🧰 Tech Stack

Python · Flask · FFmpeg · yt-dlp · APScheduler · SQLite · psutil · Video.js · JavaScript · HLS · NVIDIA NVENC

---

<div align="center">

Built by **[Zeeshan Ahmed](https://github.com/ZeeshanAhmed92)** · AI Engineer · [LinkedIn](https://www.linkedin.com/in/zeeshanahmed2015)

</div>
