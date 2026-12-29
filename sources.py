"""Free music sources that need no account and no API key: Internet Archive and Audius.

They hand out the audio file directly (the candidate is marked "direct": True), so
audio.py downloads it itself instead of asking yt-dlp, which keeps working even when
YouTube refuses a server's IP.
"""

import urllib.parse

import requests

TIMEOUT = 20
UA = {"User-Agent": "Mozilla/5.0 (AuenMusicBot)"}
AUDIO_SUFFIXES = (".mp3", ".m4a", ".ogg", ".opus")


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


def search_archive(query: str, limit: int = 5):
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
        candidate = _archive_item(identifier, doc)
        if candidate:
            candidates.append(candidate)
    return candidates


def _archive_item(identifier: str, doc: dict):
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


def search_audius(query: str, limit: int = 5):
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
        artist = _clean((track.get("user") or {}).get("name"))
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
