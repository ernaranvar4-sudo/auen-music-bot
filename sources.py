"""Free music sources that need no account and no API key.

Internet Archive and Audius hand out the audio file directly (candidate is marked
"direct": True), iTunes and Deezer give a 30 second preview of the real track, and
MusicBrainz only says how the artist and the song are spelled in its catalogue —
its answers are used to widen the search, not as songs themselves.
"""

import hashlib
import json
import re
import subprocess
import sys
import urllib.parse

import requests

from translit import to_latin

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


def _norm_name(text) -> str:
    """The name in Latin letters, so «Кино» and «KINO» are the same artist."""
    return " ".join(re.sub(r"[^\w\s]", " ", to_latin(str(text or "")).lower()).split())


def _same_artist(wanted: str, name: str) -> bool:
    """The catalogue entry names this artist, not just some song with the same word."""
    wanted, name = _norm_name(wanted), _norm_name(name)
    if not wanted or not name:
        return False
    return name == wanted or wanted in name or name in wanted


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

def _audius_candidate(track: dict, artist_hint: str = ""):
    track_id = track.get("id")
    song = _clean(track.get("title"))
    if not track_id or not song:
        return None
    artist = _clean((track.get("user") or {}).get("name")) or artist_hint
    return {
        "id": f"audius:{track_id}",
        "source": "audius",
        "title": f"{artist} — {song}" if artist else song,
        "artist": artist,
        "song": song,
        "duration": track.get("duration") or None,
        "url": f"https://api.audius.co/v1/tracks/{track_id}/stream?app_name=auen_music_bot",
        "direct": True,
    }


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
        candidate = _audius_candidate(track, artist_hint)
        if candidate:
            candidates.append(candidate)
    return candidates


def search_audius_artist(artist: str, limit: int = 8):
    """Audius: this artist's own page and everything on it."""
    try:
        response = requests.get(
            "https://api.audius.co/v1/users/search",
            params={"query": artist, "app_name": "auen_music_bot"},
            timeout=TIMEOUT,
            headers=UA,
        )
        users = response.json().get("data") or []
    except Exception:
        return []

    candidates = []
    for user in users[:5]:
        name = _clean(user.get("name")) or _clean(user.get("handle"))
        user_id = user.get("id")
        if not user_id or not _same_artist(artist, name):
            continue
        try:
            tracks = requests.get(
                f"https://api.audius.co/v1/users/{user_id}/tracks",
                params={"app_name": "auen_music_bot"},
                timeout=TIMEOUT,
                headers=UA,
            ).json().get("data") or []
        except Exception:
            continue
        for track in tracks[:limit]:
            candidate = _audius_candidate(track, artist)
            if candidate:
                candidates.append(candidate)
        if len(candidates) >= limit:
            break
    return candidates[:limit]


# --- iTunes (Apple Music) --------------------------------------------------

def _itunes_candidate(item: dict, artist_hint: str = ""):
    preview = item.get("previewUrl")
    song = _clean(item.get("trackName"))
    if not preview or not song:
        return None
    artist = _clean(item.get("artistName")) or artist_hint
    duration = item.get("trackTimeMillis")
    return {
        "id": f"itunes:{item.get('trackId') or preview[-40:]}",
        "source": "itunes",
        "title": f"{artist} - {song}" if artist else song,
        "artist": artist,
        "song": song,
        "duration": int(duration / 1000) if duration else None,
        "url": preview,
        "direct": True,
        "preview": True,
    }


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
        candidate = _itunes_candidate(item, artist_hint)
        if candidate:
            candidates.append(candidate)
    return candidates


def search_itunes_artist(artist: str, limit: int = 10):
    """iTunes: this artist's own catalogue, every song with its preview."""
    try:
        found = requests.get(
            "https://itunes.apple.com/search",
            params={"term": artist, "media": "music", "entity": "musicArtist", "limit": 5},
            timeout=TIMEOUT,
            headers=UA,
        ).json().get("results") or []
    except Exception:
        return []

    for item in found:
        artist_id = item.get("artistId")
        if not artist_id or not _same_artist(artist, item.get("artistName")):
            continue
        try:
            rows = requests.get(
                "https://itunes.apple.com/lookup",
                params={"id": artist_id, "entity": "song", "limit": limit},
                timeout=TIMEOUT,
                headers=UA,
            ).json().get("results") or []
        except Exception:
            continue
        candidates = []
        for row in rows:
            if row.get("wrapperType") not in (None, "track"):
                continue
            candidate = _itunes_candidate(row, artist)
            if candidate:
                candidates.append(candidate)
        if candidates:
            return candidates[:limit]
    return []


# --- Deezer ----------------------------------------------------------------

def _deezer_candidate(item: dict, artist_hint: str = ""):
    preview = item.get("preview")
    song = _clean(item.get("title"))
    if not preview or not song:
        return None
    artist = _clean((item.get("artist") or {}).get("name")) or artist_hint
    return {
        "id": f"deezer:{item.get('id') or preview[-40:]}",
        "source": "deezer",
        "title": f"{artist} - {song}" if artist else song,
        "artist": artist,
        "song": song,
        "duration": item.get("duration") or None,
        "url": preview,
        "direct": True,
        "preview": True,
    }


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
        candidate = _deezer_candidate(item, artist_hint)
        if candidate:
            candidates.append(candidate)
    return candidates


def search_deezer_artist(artist: str, limit: int = 10):
    """Deezer: the artist's most played tracks, each one with its preview."""
    try:
        found = requests.get(
            "https://api.deezer.com/search/artist",
            params={"q": artist, "limit": 5},
            timeout=TIMEOUT,
            headers=UA,
        ).json().get("data") or []
    except Exception:
        return []

    for item in found:
        artist_id = item.get("id")
        if not artist_id or not _same_artist(artist, item.get("name")):
            continue
        try:
            tracks = requests.get(
                f"https://api.deezer.com/artist/{artist_id}/top",
                params={"limit": limit},
                timeout=TIMEOUT,
                headers=UA,
            ).json().get("data") or []
        except Exception:
            continue
        candidates = []
        for track in tracks[:limit]:
            candidate = _deezer_candidate(track, artist)
            if candidate:
                candidates.append(candidate)
        if candidates:
            return candidates[:limit]
    return []


# --- the open web: Kazakh, Karakalpak and Uzbek music sites -----------------

DDG = "https://html.duckduckgo.com/html/"
KAZMUZ = "https://kazmuz.kz"
MUZLEM = "https://muzlem.kz"
UZHITS = "https://uzhits.net"
MP3 = re.compile(r"(?:https?:)?//[^\s\"'<>]+?\.mp3[^\s\"'<>]*|/[^\s\"'<>]+?\.mp3[^\s\"'<>]*", re.I)
SEARCH_SKIP = (
    "youtube.com", "youtu.be", "soundcloud.com", "music.apple.com", "spotify.com",
    "deezer.com", "discogs.com", "wikipedia.org", "genius.com", "amazon.",
    "facebook.com", "instagram.com", "tiktok.com", "vk.com", "ok.ru", "music.163.com",
)
SITE_TIMEOUT = 10


def _web_links(query: str, limit: int = 8):
    """Pages about the song: DuckDuckGo's plain HTML page, which answers a server too."""
    try:
        response = requests.get(DDG, params={"q": query, "kl": "wt-wt"}, timeout=TIMEOUT, headers=BROWSER_UA)
        if response.status_code != 200:
            return []
        html = response.text
    except Exception:
        return []

    links = []
    for match in re.finditer(r'href="(//duckduckgo\.com/l/\?uddg=[^"]+)"', html):
        target = urllib.parse.parse_qs(urllib.parse.urlparse("https:" + match.group(1)).query).get("uddg", [""])[0]
        if not target.startswith("http"):
            continue
        host = urllib.parse.urlparse(target).netloc.lower()
        if any(skip in host for skip in SEARCH_SKIP):
            continue
        if target not in links:
            links.append(target)
        if len(links) >= limit:
            break
    return links


def _page_songs(page: str, timeout: int = SITE_TIMEOUT):
    """The song files a music page can play, the full one before its cut or preview."""
    try:
        response = requests.get(page, timeout=timeout, headers=BROWSER_UA)
        if response.status_code != 200:
            return []
        html = response.text
    except Exception:
        return []
    every = []
    for match in MP3.finditer(html):
        raw = match.group(0).rstrip(").,;'\"").replace("\\/", "/").replace("&amp;", "&")
        if raw.startswith("//"):
            raw = "https:" + raw
        url = urllib.parse.urljoin(page, raw)
        if url.startswith("http") and url not in every:
            every.append(url)
    whole = [url for url in every if not any(word in url.lower() for word in ("cut", "preview", "sample", "trial"))]
    return (whole or every)[:3]


def _query_parts(query: str, artist_hint: str):
    """How the request reads: the artist and the song, with the artist taken out of the song."""
    artist, song = _split_title(query, artist_hint or "")
    if artist_hint and not artist:
        artist = artist_hint
    if artist_hint and _same_artist(artist_hint, artist):
        artist = artist_hint
    if artist_hint and query.lower().startswith(artist_hint.lower()):
        rest = query[len(artist_hint):].strip(" -–—|:")
        if rest:
            song = rest
    return artist, song


def _web_candidate(file_url: str, artist: str, song: str):
    return {
        "id": f"web:{hashlib.md5(file_url.encode()).hexdigest()[:12]}",
        "source": "web",
        "title": f"{artist} - {song}" if artist else song,
        "artist": artist,
        "song": song,
        "duration": None,
        "url": file_url,
        "direct": True,
    }


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", to_latin(str(text or "")).lower()).strip("-")


def search_web_songs(query: str, limit: int = 4, artist_hint: str = ""):
    """The song on the music sites of Kazakhstan, Karakalpakstan and Uzbekistan."""
    artist, song = _query_parts(query, artist_hint)
    if not song:
        return []
    candidates, seen = [], set()
    for page in _web_links(f"{query} mp3 скачать"):
        for file_url in _page_songs(page):
            if file_url in seen:
                continue
            seen.add(file_url)
            candidates.append(_web_candidate(file_url, artist, song))
            break
        if len(candidates) >= limit:
            break
    return candidates


def search_kazmuz(query: str, limit: int = 3, artist_hint: str = ""):
    """kazmuz.kz: the Kazakh catalogue, where every song has its own page and its own mp3."""
    artist, song = _query_parts(query, artist_hint)
    if not song:
        return []
    slugs = [_slug(f"{artist} {song}" if artist else song)]
    if artist:
        slugs.append(_slug(song))
    candidates, seen = [], set()
    for slug in slugs:
        if not slug or slug in seen:
            continue
        seen.add(slug)
        for file_url in _page_songs(f"{KAZMUZ}/track/{slug}")[:1]:
            candidates.append(_web_candidate(file_url, artist, song))
        if len(candidates) >= limit:
            break
    return candidates


def _site_search(url: str, data: dict, pattern: str, query: str, artist_hint: str,
                 limit: int = 3, method: str = "get"):
    """A music site's own search: its result pages, then the mp3 of the first song on each."""
    artist, song = _query_parts(query, artist_hint)
    if not song:
        return []
    try:
        if method == "post":
            response = requests.post(url, data=data, timeout=SITE_TIMEOUT, headers=BROWSER_UA)
        else:
            response = requests.get(url, params=data, timeout=SITE_TIMEOUT, headers=BROWSER_UA)
        if response.status_code != 200:
            return []
        html = response.text
    except Exception:
        return []

    origin = "{0.scheme}://{0.netloc}".format(urllib.parse.urlparse(url))
    pages = []
    for match in re.finditer(pattern, html):
        page = urllib.parse.urljoin(origin, match.group(1))
        if page not in pages:
            pages.append(page)
        if len(pages) >= 4:
            break
    candidates = []
    for page in pages:
        files = _page_songs(page)
        if not files:
            continue
        candidates.append(_web_candidate(files[0], artist, song))
        if len(candidates) >= limit:
            break
    return candidates


def search_muzlem(query: str, limit: int = 3, artist_hint: str = ""):
    """muzlem.kz: Kazakh and Karakalpak songs, through the site's own search."""
    return _site_search(
        f"{MUZLEM}/search",
        {"do": "search", "subaction": "search", "text": query},
        r'href="(?:https?://muzlem\.kz)?(/mp3/[^"]+?/)"',
        query, artist_hint, limit, method="post",
    )


def search_uzhits(query: str, limit: int = 3, artist_hint: str = ""):
    """uzhits.net: the Uzbek catalogue, through the site's own search."""
    return _site_search(
        f"{UZHITS}/index.php",
        {"do": "search", "subaction": "search", "story": query},
        r'href="(?:https?://uzhits\.net)?(/mp3/[^"]+?\.html)"',
        query, artist_hint, limit,
    )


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
