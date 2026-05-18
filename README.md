How to creat serice
https://chatgpt.com/c/69b97c0a-f084-8323-a0ba-111d09d4253f

New Ubunut PC Setup
====================

Install latest ffmpeg 
---------------------
sudo add-apt-repository ppa:savoury1/ffmpeg4
sudo apt update
sudo apt install ffmpeg

Install python pkgs
-------------------
sudo apt update
sudo apt install -y python3-pip
python3 -m pip install --user flask
python3 -m pip install --user apscheduler
python3 -m pip install --user psutil

Install YouTube support (yt-dlp + cookie extraction)
----------------------------------------------------
sudo apt install -y libsecret-1-0 libffi-dev libssl-dev build-essential
python3 -m pip install --user yt-dlp secretstorage

Notes:
- yt-dlp is only loaded when a YouTube URL is added as a source — install is optional otherwise.
- secretstorage is only required for `--cookies-from-browser chrome` (Linux Secret Service).
- To record age-gated / member-only content, set the "YouTube Cookies — Browser" or
  "YouTube Cookies — File Path" field on the Settings page.


Install ffmpeg with GPU support on Ubunutu 12.04
------------------------------------------------
#  FFmpeg Build with NVENC, CUDA, and FFplay on Ubuntu

#  Install system dependencies

sudo apt update
sudo apt install -y \
    build-essential pkg-config yasm nasm cmake git \
    libx264-dev libx265-dev libvpx-dev libfdk-aac-dev \
    libfreetype6-dev libmp3lame-dev libopus-dev libass-dev \
    libdrm-dev libharfbuzz-dev libfontconfig1-dev


Note: libfreetype6-dev is required for drawtext.
libharfbuzz-dev improves text rendering for complex scripts.

#  Install NVIDIA driver and CUDA support

sudo apt install nvidia-driver-570

# Optional: verify driver
nvidia-smi


#  Make sure NVENC libraries are available:

dpkg -l | grep nvidia-encode
ls /usr/local/include/ffnvcodec/nvEncodeAPI.h


#  If not present, install nv-codec-headers:

git clone https://github.com/FFmpeg/nv-codec-headers.git
cd nv-codec-headers
make
sudo make install
sudo ldconfig


#  Clone FFmpeg source
git clone https://git.ffmpeg.org/ffmpeg.git
cd ffmpeg
./configure --prefix=/usr/local --enable-gpl --enable-nonfree --enable-libx264 --enable-libx265 --enable-libvpx --enable-libfdk-aac --enable-libfreetype --enable-libmp3lame --enable-libopus --enable-libass --enable-ffplay --enable-nvenc --enable-cuda --enable-cuvid --enable-libdrm --enable-libharfbuzz

make -j$(nproc)
sudo make install

# Verify build
ffmpeg -version
ffmpeg -filters | grep drawtext
ffmpeg -encoders | grep nvenc
ffplay -version




  
### If tv source url not works fix it by

sudo ip route add 224.0.0.0/4 dev enp3s0



To DO
Trascoding script
Session clear task-----Done
Side menu for channel---- Done
Right side gallery with text--- Done
Trimm with playback multiple--- Done
Create date at midnight --- Done
Delete recrod folder
Recycling.


# ffmpeg_tv_record

Create dashboard


rtsp Test url: 
   rtsp://170.93.143.139/rtplive/470011e600ef003a004ee33696235daa
   http://77.222.181.11:8080/mjpg/video.mjpg
   http://61.211.241.239/nphMotionJpeg?Resolution=320x240&Quality=Standard
   http://takemotopiano.aa1.netvolante.jp:8190/nphMotionJpeg?Resolution=640x480&Quality=Standard&Framerate=30
   
https://d2zihajmogu5jn.cloudfront.net/bipbop-advanced/bipbop_16x9_variant.m3u8

Record rtsp:
   ffmpeg -i "http://takemotopiano.aa1.netvolante.jp:8190/nphMotionJpeg?Resolution=640x480&Quality=Standard&Framerate=30" -c copy -f segment -segment_time 20 -reset_timestamps 1 -strftime 1 "recordings\test.mp4"


TV URL:

Z_News : udp://@224.2.2.20:3000
aajTak : udp://@224.2.2.208:3000


Generate video
--------------
ffmpeg -f lavfi -i "testsrc=duration=60:size=1280x720:rate=25" -vf "drawtext=text='%{pts\:hms}.%{eif\:mod(trunc(1000*t)\,1000)\:d\:03}':x=20:y=40:fontsize=48:fontcolor=white:box=1:boxcolor=black" -c:v libx264 -pix_fmt yuv420p test_timestamps_60s.mp4


record 24 hours:
----------------
ffmpeg -f lavfi -i "testsrc=size=1280x720:rate=5:duration=86400"  -vf "drawtext=text='%{pts\:hms}.%{eif\:mod(trunc(1000*t)\,1000)\:d\:03}':x=20:y=40:fontsize=48:fontcolor=white:box=1:boxcolor=black@0.5"  -c:v libx264 -preset ultrafast -pix_fmt yuv420p  -f segment -segment_time 300 -reset_timestamps 1 test_24h_%03d.ts



Stream command:
--------------
ffmpeg -re -i test_timestamps_60s.mp4 -c copy -f mpegts udp://127.0.0.1:1234


Recrod command:
---------------
ffmpeg -i "udp://127.0.0.1:1234" -c copy -f segment -segment_time 10 -reset_timestamps 1 -strftime 1 "recordings/test_%Y-%m-%d_%H-%M-%S.mp4"
ffmpeg -i "rtsp://127.0.0.1:8554/mystream" -c copy -f segment -segment_time 10 -reset_timestamps 1 -strftime 1 "recordings/test_%Y-%m-%d_%H-%M-%S.mp4"


ffmpeg -i "udp://@224.2.2.20:3000" -c copy -f segment -segment_time 10 -reset_timestamps 1 -strftime 1 "recordings/SRC1_%Y-%m-%d_%H-%M-%S.mp4"
ffmpeg -i "udp://@224.2.2.207:3000" -c copy -f segment -segment_time 10 -reset_timestamps 1 -strftime 1 "recordings/SRC2_%Y-%m-%d_%H-%M-%S.mp4"
ffmpeg -i "udp://@224.2.2.208:3000" -c copy -f segment -segment_time 10 -reset_timestamps 1 -strftime 1 "recordings/SRC3_%Y-%m-%d_%H-%M-%S.mp4"


ffmpeg -i "udp://@224.2.2.20:3000" -c copy -f segment -segment_time 300 -reset_timestamps 1 -strftime 1 -t 01:00:00 "recordings/SRC1_%Y-%m-%d_%H-%M-%S.mp4"

Record in ts format
--------------------
ffmpeg -i "udp://@224.2.2.20:3000" -c copy -f segment -segment_time 20 -reset_timestamps 1 -strftime 1 -t 00:01:00 "recording_ts\SRC1_%Y-%m-%d_%H-%M-%S.ts"




stop at 59 second
ffmpeg -i "udp://127.0.0.1:1234" -c copy -f segment -segment_time 10 -reset_timestamps 1 -strftime 1 -t 00:00:59 "recordings/test_%Y-%m-%d_%H-%M-%S.mp4"
ffmpeg -i "udp://127.0.0.1:1234" -c copy -f segment -segment_time 10 -reset_timestamps 1 -strftime 1 "recordings/test_%Y-%m-%d_%H-%M-%S.mp4"


ffmpeg -i "udp://127.0.0.1:1234" -c copy -f segment -segment_time 10 -reset_timestamps 1 -strftime 1 -movflags +faststart "recordings/test_%Y-%m-%d_%H-%M-%S.mp4"

Concate
========
Get-ChildItem recording_ts\SRC1_*.ts | ForEach-Object { "file '$($_.FullName)'" } | Out-File file_list.txt -Encoding ascii


ffmpeg -i "udp://@224.2.2.20:3000" -c copy -f hls -hls_time 20 -hls_list_size 0 -strftime 1 -t 00:02:00 "recordings_m3u8/output_%Y-%m-%d_%H-%M-%S.m3u8"



ffmpeg -hide_banner -loglevel info -y -i udp://@224.2.2.20:3000 -c copy -t 00:02:00 -f hls -hls_time 30 -hls_list_size 0 -hls_flags append_list+omit_endlist+program_date_time+split_by_time RECORD/%Y-%m-%d/1_%H-%M-%S.ts RECORD/%Y-%m-%d/1.

ffmpeg -hide_banner -loglevel info -y -i udp://@224.2.2.20:3000 -c copy -t 00:02:00 -f hls -hls_time 30 -hls_list_size 0 -hls_flags append_list+omit_endlist+program_date_time+split_by_time -hls_segment_filename "RECORD/%Y-%m-%d/1_%H-%M-%S.ts" "RECORD/%Y-%m-%d/1.m3u8" -strftime 1



This command works
ffmpeg -y -i udp://@224.2.2.20:3000 -c copy -t 00:02:00 -f hls -hls_time 30 -hls_list_size 0 -hls_flags append_list+omit_endlist+program_date_time+split_by_time -strftime 1 -hls_segment_filename "RECORD/2025-10-08/1_%H-%M-%S.ts" "RECORD/2025-10-08/1.m3u8"


ffmpeg -y -i udp://@224.2.2.20:3000 -c copy -t 00:02:00 -f hls -hls_time 30 -hls_list_size 0 -hls_flags append_list+omit_endlist+program_date_time+split_by_time -strftime 1 -hls_segment_filename "RECORD/%Y-%m-%d/1_%H-%M-%S.ts" "RECORD/%Y-%m-%d/1.m3u8"



ffmpeg -y -i udp://@224.2.2.20:3000 -c copy -t 00:02:00 -f hls -hls_time 20 -hls_list_size 0 -hls_flags append_list+omit_endlist+program_date_time+split_by_time -strftime 1 -strftime_mkdir 1 -hls_segment_filename "RECORD/%Y-%m-%d/1_%H-%M-%S.ts" "RECORD/1.m3u8"


ffmpeg -y -i udp://@224.2.2.20:3000 -c copy -t 00:02:00 -f hls -hls_time 20 -hls_list_size 0 -hls_flags append_list+omit_endlist+program_date_time+split_by_time -strftime 1 -strftime_mkdir 1 -hls_segment_filename "RECORD/%Y-%m-%d/1_%H-%M-%S.ts" "RECORD/1.m3u8"


This command works
ffmpeg -i udp://@224.2.2.20:3000 -c copy -f hls -hls_time 20 -hls_list_size 0 -strftime 1 -t 00:02:00 "RECORD/%Y-%m-%d/%Y-%m-%d_%H-%M-%S.m3u8"


ffmpeg  -y -i "rtsp://127.0.0.1:8554/mystream" -c copy -t 180 -f hls -hls_time 20 -hls_list_size 0 -hls_flags append_list+program_date_time+split_by_time -strftime 1 -strftime_mkdir 1 -hls_segment_filename "%Y-%m-%d/CAM01_%H-%M-%S.ts" CAM01.m3u8


ffmpeg -y -i "rtsp://127.0.0.1:8554/mystream" -c copy -t 180 -f segment -segment_time 20 -segment_format mpegts -reset_timestamps 0 -strftime 1 -strftime_mkdir 1 "%Y-%m-%d/CAM01_%H-%M-%S.ts"


ffmpeg -y -i "udp://@224.2.2.20:3000" -c copy -t 60 -f segment -segment_time 10 -segment_format mpegts -reset_timestamps 0 -strftime 1 -strftime_mkdir 1 "%Y-%m-%d/CAM01_H-%M-%S.ts"

ffmpeg -y -i "udp://@224.2.2.20:3000" -c copy -t 60 -f segment -segment_time 10 -segment_format mpegts -reset_timestamps 0 -strftime 1 -strftime_mkdir 1 "%Y-%m-%d/CAM01_-%M-%S.ts"







