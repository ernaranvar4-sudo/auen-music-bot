"""Download a candidate and turn it into an MP3 that Telegram plays right away."""

import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import requests

from config import CACHE_DIR, MAX_AUDIO_BYTES

YTDLP = [sys.executable, "-m", "yt_dlp"]
QUALITIES = ("128K", "96K", "64K", "48K")
DOWNLOAD_TIMEOUT = 90
ATTEMPT_BUDGET = 150
RAW_SUFFIXES = (".m4a", ".webm", ".opus", ".mp3", ".ogg", ".aac", ".mp4", ".wav")


def _find_ffmpeg():
    """ffmpeg from the system, or the one the imageio-ffmpeg package brings along.

    yt-dlp only looks for a binary called "ffmpeg", so the packaged one gets a proper
    name in a small directory of its own.
    """
    found = shutil.which("ffmpeg")
    if found:
        return found
    try:
        import imageio_ffmpeg

        exe = imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None
    if not exe:
        return None
    link_dir = Path(tempfile.gettempdir()) / "auen-ffmpeg"
    link = link_dir / "ffmpeg"
    try:
        link_dir.mkdir(parents=True, exist_ok=True)
        if not link.exists():
            link.symlink_to(exe)
    except Exception:
        return exe
    return str(link) if link.exists() else exe


FFMPEG = _find_ffmpeg()

# YouTube answers datacenter IPs with "Sign in to confirm you're not a bot" on its
# default web client, so other clients are asked one after another until one plays.
YOUTUBE_CLIENTS = (
    ["--extractor-args", "youtube:player_client=web_safari,web"],
    ["--extractor-args", "youtube:player_client=mweb"],
    ["--extractor-args", "youtube:player_client=tv"],
    ["--extractor-args", "youtube:player_client=android_vr,ios"],
    [],
)

_locks = {}
_locks_guard = threading.Lock()
UA_HEADERS = {"User-Agent": "Mozilla/5.0 (AuenMusicBot)"}


def _dir_lock(path: Path):
    """One download per file: two taps on the same song must not fight over the folder."""
    key = str(path)
    with _locks_guard:
        lock = _locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _locks[key] = lock
        return lock


def _cookies_args():
    """A YouTube account's cookies, when they were given: they pass the bot check."""
    import os

    for path in (os.environ.get("YT_COOKIES_FILE"), "data/yt_cookies.txt"):
        if path and Path(path).is_file() and Path(path).stat().st_size > 0:
            return ["--cookies", str(path)]
    return []


def _base_args():
    args = YTDLP + [
        "-f", "bestaudio/best",
        "--no-playlist", "--no-warnings", "--ignore-errors",
        "--socket-timeout", "20", "--retries", "2", "--extractor-retries", "2",
    ]
    if FFMPEG:
        args += ["--ffmpeg-location", str(Path(FFMPEG).parent)]
    return args + _cookies_args()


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


def _convert(src: Path, out_dir: Path, quality: str):
    """Turn whatever yt-dlp saved into an mp3 of the asked bitrate."""
    out = out_dir / "song.mp3"
    if out.exists():
        out.unlink()
    if not FFMPEG:
        if src.suffix.lower() == ".mp3":
            shutil.copyfile(src, out)
            return (out if out.exists() and out.stat().st_size > 0 else None), "no ffmpeg"
        return None, "ffmpeg is missing"
    cmd = [FFMPEG, "-y", "-hide_banner", "-loglevel", "error", "-i", str(src), "-vn",
           "-b:a", quality.lower(), str(out)]
    _ok, log = _run(cmd, 240)
    return (out if out.exists() and out.stat().st_size > 0 else None), log


def _raw_file(out_dir: Path):
    files = [
        f for f in out_dir.iterdir()
        if f.is_file() and f.suffix.lower() in RAW_SUFFIXES and f.name != "song.mp3"
    ]
    return max(files, key=lambda f: f.stat().st_size) if files else None


def _extract(url: str, out_dir: Path, quality: str, extra=()):
    """Download the audio track and convert it; returns (mp3 path or None, log)."""
    for old in out_dir.glob("*.mp3"):
        old.unlink()
    for old in out_dir.iterdir():
        if old.is_file() and old.suffix.lower() in RAW_SUFFIXES and old.name != "song.mp3":
            old.unlink()
    cmd = _base_args() + list(extra) + [
        "-o", str(out_dir / "%(id)s.%(ext)s"),
        url,
    ]
    _ok, log = _run(cmd, DOWNLOAD_TIMEOUT)
    raw = _raw_file(out_dir)
    if not raw:
        return None, log
    if raw.suffix.lower() == ".mp3":
        out = out_dir / "song.mp3"
        shutil.copyfile(raw, out)
        return out, log
    path, convert_log = _convert(raw, out_dir, quality)
    return path, convert_log or log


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


def _fetch_file(url: str, out_dir: Path):
    """Get the audio file of a direct source (Archive, Audius) as it is."""
    last = ""
    for _ in range(2):
        try:
            response = requests.get(url, stream=True, timeout=60, headers=UA_HEADERS)
            response.raise_for_status()
            raw = out_dir / "source.bin"
            with open(raw, "wb") as handle:
                for chunk in response.iter_content(1 << 16):
                    if chunk:
                        handle.write(chunk)
            if raw.stat().st_size > 0:
                return raw, ""
            last = "empty file"
        except Exception as exc:
            last = str(exc)
    return None, last


def _download_direct(url: str, out_dir: Path):
    raw, log = _fetch_file(url, out_dir)
    if not raw:
        return {"error": "download failed", "log": log}
    for quality in QUALITIES:
        path, log = _convert(raw, out_dir, quality)
        if not path:
            continue
        if path.stat().st_size <= MAX_AUDIO_BYTES:
            return {"path": path, "thumbnail": None, "size": path.stat().st_size}
    return {"error": "download failed", "log": log}


def _download_ytdlp(url: str, out_dir: Path):
    last_log = ""
    started = time.time()
    for extra in _client_variants(url):
        if time.time() - started > ATTEMPT_BUDGET:
            return {"error": "download failed", "log": last_log or "time budget is over"}
        path, log = _extract(url, out_dir, QUALITIES[0], extra)
        last_log = log or last_log
        if not path:
            continue  # this client cannot play the track, ask the next one
        if path.stat().st_size <= MAX_AUDIO_BYTES:
            return {"path": path, "thumbnail": fetch_thumbnail(url, out_dir), "size": path.stat().st_size}
        # Too big for Telegram: convert the same downloaded file to a lower bitrate.
        raw = _raw_file(out_dir)
        if raw:
            for quality in QUALITIES[1:]:
                smaller, log = _convert(raw, out_dir, quality)
                last_log = log or last_log
                if smaller and smaller.stat().st_size <= MAX_AUDIO_BYTES:
                    return {"path": smaller, "thumbnail": fetch_thumbnail(url, out_dir),
                            "size": smaller.stat().st_size}
    return {"error": "download failed", "log": last_log}


_probe_cache = {}
_probe_lock = threading.Lock()
PROBE_CACHE_TTL = 1800


def probe(candidate: dict) -> bool:
    """A cheap check before a song is shown: will download_audio() be able to fetch it?"""
    url = candidate.get("url") or ""
    if not url:
        return False
    key = candidate.get("id") or url
    with _probe_lock:
        cached = _probe_cache.get(key)
        if cached and time.time() - cached[1] < PROBE_CACHE_TTL:
            return cached[0]
    if candidate.get("direct"):
        result = _probe_direct(url)
    else:
        result = _probe_ytdlp(url)
    with _probe_lock:
        _probe_cache[key] = (result, time.time())
    return result


def _probe_direct(url: str) -> bool:
    try:
        response = requests.get(
            url, headers={**UA_HEADERS, "Range": "bytes=0-2047"}, stream=True, timeout=12
        )
        if response.status_code not in (200, 206):
            return False
        chunk = next(response.iter_content(1024), b"")
        response.close()
        return len(chunk) > 0
    except Exception:
        return False


def _probe_ytdlp(url: str, timeout: int = 10) -> bool:
    for extra in _client_variants(url):
        cmd = _base_args() + list(extra) + ["--simulate", "--print", "%(id)s", url]
        ok, _log = _run(cmd, timeout)
        if ok:
            return True
    return False


def download_audio(candidate: dict) -> dict:
    """Return {'path', 'thumbnail', 'size'} or {'error': '...', 'log': '...'}."""
    url = candidate.get("url") or ""
    if not url:
        return {"error": "no url"}
    out_dir = CACHE_DIR / _safe_name(candidate["id"])
    out_dir.mkdir(parents=True, exist_ok=True)

    with _dir_lock(out_dir):
        for existing in sorted(out_dir.glob("*.mp3")):
            if 0 < existing.stat().st_size <= MAX_AUDIO_BYTES:
                thumb = next(iter(sorted(out_dir.glob("cover*.jpg"))), None) or fetch_thumbnail(url, out_dir)
                return {"path": existing, "thumbnail": thumb, "size": existing.stat().st_size}

        if candidate.get("direct"):
            return _download_direct(url, out_dir)
        return _download_ytdlp(url, out_dir)
