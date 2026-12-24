# YouTube-videos-download-bot
# Samsung E2252 YouTube Downloader Telegram Bot

A lightweight Telegram bot built for **Render's free Web Service** tier using **Webhook mode**. It downloads YouTube links and converts them into formats tuned for the **Samsung Metro E2252** keypad phone alongside standard MP4 video.

## Supported Formats

- **MP3 (Samsung E2252 Compatible):** `libmp3lame`, constant bitrate (CBR) `128 kbps` (plus optional `96 kbps`), `44100 Hz`, stereo, `ID3v2.3` tags, stripped metadata/cover art, and Xing header disabled (`-write_xing 0`) for smooth playback on older keypad phones.
- **3GP (Samsung E2252 Video):** `176x144` (QCIF) resolution with aspect-ratio padding, `15 fps`, `h263` video codec, and mono low-bitrate audio.
- **MP4 (Standard):** Capped at `480p` with `+faststart` so outputs stay compact and within Telegram's `50 MB` bot upload limit.

## Project Files

```text
.
├── main.py
├── requirements.txt
├── Dockerfile
└── README.md
