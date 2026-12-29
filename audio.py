"""Download a candidate and turn it into an MP3 that Telegram plays right away."""

import re
import shutil
import subprocess
import sys
from pathlib import Path

from config import CACHE_DIR, MAX_AUDIO_BYTES

YTDLP = [sys.executable, "-m", "yt_dlp"]
QUALITIES = ("128K", "96K", "64K", "48K")
DOWNLOAD_TIMEOUT = 240
FFMPEG = shutil.which("ffmpeg")

# YouTube answers datacenter IPs with "Sign in to confirm you're not a bot" on its
# default web client, so other clients are asked one after another until one plays.
YOUTUBE_CLIENTS = (
    [],
    ["--extractor-args", "youtube:player_client=android_vr"],
    ["--extractor-args", "youtube:player_client=tv_simply"],
    ["--extractor-args", "youtube:player_client=ios"],
    ["--extractor-args", "youtube:player_client=default,-web"],
)


def _base_args():
    args = YTDLP + [
        "-f", "bestaudio/best",
        "--no-playlist", "--no-warnings", "--ignore-errors",
        "--socket-timeout", "20", "--retries", "2", "--extractor-retries", "2",
    ]
    if FFMPEG:
        args += ["--ffmpeg-location", str(Path(FFMPEG).parent)]
    return args


def _run(cmd, timeout):
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except Exception as exc:
        return False, str(exc)
    return proc.returncode == 0, (proc.stderr or proc.stdout or "")[-1200:]


def _client_variants(url: str):
    if "youtube.com" in url or "youtu.be" in url:
        return YOUTUBE_CLIENTS
    return ([],)


def _extract(url: str, out_dir: Path, quality: str, extra=()):
    for old in out_dir.glob("*.mp3"):
        old.unlink()
    cmd = _base_args() + list(extra) + [
        "-x", "--audio-format", "mp3", "--audio-quality", quality,
        "--embed-metadata",
        "-o", str(out_dir / "%(id)s.%(ext)s"),
        url,
    ]
    _ok, log = _run(cmd, DOWNLOAD_TIMEOUT)
    files = [f for f in out_dir.glob("*.mp3") if f.stat().st_size > 0]
    return (files[0] if files else None), log


def fetch_thumbnail(url: str, out_dir: Path):
    cmd = _base_args() + [
        "--skip-download", "--write-thumbnail", "--convert-thumbnails", "jpg",
        "-o", str(out_dir / "cover"),
        url,
    ]
    _run(cmd, 90)
    for path in sorted(out_dir.glob("cover*.jpg")):
        if path.stat().st_size > 0:
            return path
    return None


def _safe_name(key: str) -> str:
    return re.sub(r"[^\w.-]+", "_", key)[-80:]


def download_audio(candidate: dict) -> dict:
    """Return {'path', 'thumbnail', 'size'} or {'error': '...', 'log': '...'}."""
    url = candidate.get("url") or ""
    if not url:
        return {"error": "no url"}
    out_dir = CACHE_DIR / _safe_name(candidate["id"])
    out_dir.mkdir(parents=True, exist_ok=True)

    for existing in sorted(out_dir.glob("*.mp3")):
        if 0 < existing.stat().st_size <= MAX_AUDIO_BYTES:
            thumb = next(iter(sorted(out_dir.glob("cover*.jpg"))), None) or fetch_thumbnail(url, out_dir)
            return {"path": existing, "thumbnail": thumb, "size": existing.stat().st_size}

    last_log = ""
    for extra in _client_variants(url):
        # 128 kbps first; if the file would be too big for Telegram, go lower.
        for quality in QUALITIES:
            path, log = _extract(url, out_dir, quality, extra)
            last_log = log or last_log
            if not path:
                break  # this client cannot play the track, ask the next one
            size = path.stat().st_size
            if size <= MAX_AUDIO_BYTES:
                return {"path": path, "thumbnail": fetch_thumbnail(url, out_dir), "size": size}
    return {"error": "download failed", "log": last_log}
