"""Free music sources that need no account and no API key.

Internet Archive and Audius hand out the audio file directly (candidate is marked
"direct": True), iTunes and Deezer give a 30 second preview of the real track, and
MusicBrainz only says how the artist and the song are spelled in its catalogue —
its answers are used to widen the search, not as songs themselves.
"""

import json
import re
import subprocess
import sys
import urllib.parse

import requests

TIMEOUT = 20
UA = {"User-Agent": "Mozilla/5.0 (AuenMusicBot)"}
BROWSER_UA = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/122.0 Safari/537.36",
    "Accept-Language": "kk,ru,en",
}
MUSICBRAINZ_UA = {"User-Agent": "AuenMusicBot/1.0 (https://github.com/ernaranvar4-sudo/auen-music-bot)"}
AUDIO_SUFFIXES = (".mp3", ".m4a", ".ogg", ".opus")
MUSIC_HOSTS = ("soundcloud.com/", "youtube.com/watch", "youtu.be/", "music.youtube.com/watch")


def _clean(text) -> str:
    return " ".join(str(text or "").split())


def _split_title(title: str, creator: str):
    title = _clean(title)
    for sep in (" - ", " – ", " — "):
        if sep in title:
            artist, song = title.split(sep, 1)
            if artist.strip() and song.strip():
                return _clean(artist), _clean(song)
    return _clean(creator), title


# --- Internet Archive ------------------------------------------------------

def search_archive(query: str, limit: int = 5, artist_hint: str = ""):
    """Internet Archive: find audio items, then pick the playable file of each item."""
    params = {
        "q": f"mediatype:audio AND ({query})",
        "fl[]": ["identifier", "title", "creator"],
        "rows": str(limit),
        "page": "1",
        "output": "json",
    }
    try:
        response = requests.get("https://archive.org/advancedsearch.php", params=params, timeout=TIMEOUT, headers=UA)
        docs = response.json().get("response", {}).get("docs", [])
    except Exception:
        return []

    candidates = []
    for doc in docs:
        identifier = doc.get("identifier")
        if not identifier:
            continue
        candidate = _archive_item(identifier, doc, artist_hint)
        if candidate:
            candidates.append(candidate)
    return candidates


def _archive_item(identifier: str, doc: dict, artist_hint: str = ""):
    try:
        meta = requests.get(f"https://archive.org/metadata/{identifier}", timeout=TIMEOUT, headers=UA).json()
    except Exception:
        return None

    best = None
    for item in meta.get("files") or []:
        name = item.get("name") or ""
        if not name.lower().endswith(AUDIO_SUFFIXES):
            continue
        length = item.get("length")
        try:
            duration = int(float(length)) if length else None
        except (TypeError, ValueError):
            duration = None
        if duration and duration > 900:
            continue
        try:
            size = int(item.get("size") or 0)
        except (TypeError, ValueError):
            size = 0
        score = (1 if duration and 30 <= duration <= 480 else 0, size)
        if best is None or score > best[0]:
            best = (score, name, duration)
    if not best:
        return None

    info = meta.get("metadata") or {}
    artist, song = _split_title(info.get("title") or doc.get("title") or identifier,
                                info.get("creator") or doc.get("creator") or "")
    if artist_hint and not artist:
        artist = artist_hint
    if not song:
        return None
    return {
        "id": f"archive:{identifier}:{best[1]}",
        "source": "archive",
        "title": _clean(info.get("title") or song),
        "artist": artist,
        "song": song,
        "duration": best[2],
        "url": f"https://archive.org/download/{identifier}/{urllib.parse.quote(best[1])}",
        "direct": True,
    }


# --- Audius ----------------------------------------------------------------

def search_audius(query: str, limit: int = 5, artist_hint: str = ""):
    """Audius: a free music network with an open HTTP API and no key needed."""
    try:
        response = requests.get(
            "https://api.audius.co/v1/tracks/search",
            params={"query": query, "app_name": "auen_music_bot"},
            timeout=TIMEOUT,
            headers=UA,
        )
        tracks = response.json().get("data") or []
    except Exception:
        return []

    candidates = []
    for track in tracks[:limit]:
        track_id = track.get("id")
        song = _clean(track.get("title"))
        if not track_id or not song:
            continue
        artist = _clean((track.get("user") or {}).get("name")) or artist_hint
        candidates.append({
            "id": f"audius:{track_id}",
            "source": "audius",
            "title": f"{artist} — {song}" if artist else song,
            "artist": artist,
            "song": song,
            "duration": track.get("duration") or None,
            "url": f"https://api.audius.co/v1/tracks/{track_id}/stream?app_name=auen_music_bot",
            "direct": True,
        })
    return candidates


# --- iTunes (Apple Music) --------------------------------------------------

def search_itunes(query: str, limit: int = 8, artist_hint: str = ""):
    """iTunes Search API: real catalogue entries with a short playable preview."""
    items = []
    for country in (None, "kz"):
        params = {"term": query, "media": "music", "entity": "song", "limit": limit}
        if country:
            params["country"] = country
        try:
            response = requests.get("https://itunes.apple.com/search", params=params, timeout=TIMEOUT, headers=UA)
            items = response.json().get("results") or []
        except Exception:
            items = []
        if items:
            break

    candidates = []
    for item in items:
        preview = item.get("previewUrl")
        song = _clean(item.get("trackName"))
        if not preview or not song:
            continue
        artist = _clean(item.get("artistName")) or artist_hint
        duration = item.get("trackTimeMillis")
        candidates.append({
            "id": f"itunes:{item.get('trackId') or preview[-40:]}",
            "source": "itunes",
            "title": f"{artist} - {song}" if artist else song,
            "artist": artist,
            "song": song,
            "duration": int(duration / 1000) if duration else None,
            "url": preview,
            "direct": True,
            "preview": True,
        })
    return candidates


# --- Deezer ----------------------------------------------------------------

def search_deezer(query: str, limit: int = 8, artist_hint: str = ""):
    """Deezer's open catalogue search: a short playable preview for every track."""
    try:
        response = requests.get(
            "https://api.deezer.com/search",
            params={"q": query, "limit": limit},
            timeout=TIMEOUT,
            headers=UA,
        )
        items = response.json().get("data") or []
    except Exception:
        return []

    candidates = []
    for item in items:
        preview = item.get("preview")
        song = _clean(item.get("title"))
        if not preview or not song:
            continue
        artist = _clean((item.get("artist") or {}).get("name")) or artist_hint
        candidates.append({
            "id": f"deezer:{item.get('id') or preview[-40:]}",
            "source": "deezer",
            "title": f"{artist} - {song}" if artist else song,
            "artist": artist,
            "song": song,
            "duration": item.get("duration") or None,
            "url": preview,
            "direct": True,
            "preview": True,
        })
    return candidates


# --- MusicBrainz -----------------------------------------------------------

def musicbrainz_names(query: str, limit: int = 5):
    """How the catalogue spells this artist and song, to correct a wrong spelling."""
    try:
        response = requests.get(
            "https://musicbrainz.org/ws/2/recording",
            params={"query": query, "fmt": "json", "limit": limit},
            timeout=TIMEOUT,
            headers=MUSICBRAINZ_UA,
        )
        records = response.json().get("recordings") or []
    except Exception:
        return []

    names = []
    for record in records:
        title = _clean(record.get("title"))
        artist = ""
        credits = record.get("artist-credit") or []
        if credits and isinstance(credits[0], dict):
            artist = _clean(credits[0].get("name"))
        if title and (artist or title):
            names.append({"artist": artist, "song": title})
    return names


# --- Google ----------------------------------------------------------------

def _ytdlp_title(url: str, timeout: int = 15):
    cmd = [sys.executable, "-m", "yt_dlp", "-J", "--no-playlist", "--no-warnings", "--socket-timeout", "8", url]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        info = json.loads(proc.stdout or "{}")
    except Exception:
        return None
    title = _clean(info.get("title"))
    if not title:
        return None
    duration = info.get("duration")
    try:
        duration = int(duration) if duration else None
    except (TypeError, ValueError):
        duration = None
    return {"title": title, "duration": duration, "uploader": info.get("uploader") or info.get("channel") or ""}


def search_google(query: str, limit: int = 3, artist_hint: str = ""):
    """Google as a last resort: find pages about the song, then ask their own metadata."""
    try:
        response = requests.get(
            "https://www.google.com/search",
            params={"q": f"{query} song", "num": "10", "hl": "kk"},
            timeout=TIMEOUT,
            headers=BROWSER_UA,
        )
        if response.status_code != 200:
            return []
        html = response.text
    except Exception:
        return []

    links = re.findall(r'href="/url\?q=(https?://[^&"]+)', html)
    links += re.findall(r'href="(https?://[^"]+)"', html)
    candidates = []
    seen = set()
    for url in links:
        if any(host in url for host in MUSIC_HOSTS) and url not in seen:
            seen.add(url)
            info = _ytdlp_title(url)
            if not info:
                continue
            artist, song = _split_title(info["title"], info["uploader"])
            if artist_hint and not artist:
                artist = artist_hint
            source = "soundcloud" if "soundcloud.com" in url else "youtube"
            candidates.append({
                "id": f"google:{abs(hash(url))}",
                "source": source,
                "title": info["title"],
                "artist": artist,
                "song": song,
                "duration": info["duration"],
                "url": url,
            })
        if len(candidates) >= limit:
            break
    return candidates
