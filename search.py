"""Find songs across many open sources, widen the query when needed, keep what can be sent."""

import difflib
import json
import re
import subprocess
import sys
import time
import unicodedata
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed

from audio import _cookies_args, probe
from sources import (
    musicbrainz_names,
    search_archive,
    search_audius,
    search_audius_artist,
    search_deezer,
    search_deezer_artist,
    search_google,
    search_itunes,
    search_itunes_artist,
    search_kazmuz,
    search_muzlem,
    search_uzhits,
    search_web_songs,
)
from translit import to_latin

YTDLP = [sys.executable, "-m", "yt_dlp"]

SEARCH_LIMIT = 12
CALL_TIMEOUT = 28
TOTAL_BUDGET = 52.0
MAX_RESULTS = 36
PLAYABLE_LIMIT = 30
PROBE_WORKERS = 16
PROBE_BUDGET = 32.0
PROBE_PER_SOURCE = 18
SOURCE_FAIL_LIMIT = 5
PROBE_ORDER = ("archive", "web", "audius", "soundcloud", "deezer", "itunes", "youtube_music", "youtube")

NOISE = (
    "official", "officiel", "video", "audio", "lyrics", "lyric", "visualizer",
    "клип", "премьера", "premiere", "hd", "hq", "4k", "mv", "music video",
    "текст", "караоке", "karaoke", "audio only",
)

# These versions of a song come after the original one.
VARIANT_WORDS = (
    "remix", "slowed", "reverb", "cover", "live", "karaoke", "караоке", "mashup",
    "mix", "edit", "version", "nightcore", "speed", "up", "speedup", "instrumental",
    "minus", "минус", "acoustic", "8d", "tiktok", "sped",
)

BRACKETS = re.compile(r"[\(\[\{][^\)\]\}]*[\)\]\}]")
SPLIT = re.compile(r"\s+[-–—]\s+")


def _norm(text: str) -> str:
    text = unicodedata.normalize("NFKD", text or "").lower()
    text = "".join(ch if ch.isalnum() else " " for ch in text)
    return " ".join(text.split())


def _clean_title(title: str) -> str:
    def drop(match):
        inner = match.group(0).lower()
        return " " if any(word in inner for word in NOISE) else match.group(0)

    text = BRACKETS.sub(drop, title)
    text = re.sub(r"\s+", " ", text).strip()
    return text.strip(" -–—|/")


def _clean_artist(name: str) -> str:
    text = " ".join((name or "").split())
    for suffix in (" - Topic", "VEVO", "Official", "OFFICIAL", "Official Channel"):
        if text.endswith(suffix):
            text = text[: -len(suffix)].strip()
    return text


def _split_title(title: str, uploader: str):
    clean = _clean_title(title)
    parts = SPLIT.split(clean, maxsplit=1)
    if len(parts) == 2 and parts[0].strip() and parts[1].strip():
        return _clean_artist(parts[0]), parts[1].strip()
    return _clean_artist(uploader), clean.strip()


def _entry(source: str, item: dict):
    title = item.get("title") or ""
    if not title:
        return None
    artist, song = _split_title(title, item.get("uploader") or item.get("channel") or "")
    if not song:
        return None
    duration = item.get("duration")
    if duration is not None:
        try:
            duration = int(round(float(duration)))
        except (TypeError, ValueError):
            duration = None
    vid = str(item.get("id") or "")
    url = item.get("webpage_url") or item.get("url") or ""
    if url and not url.startswith("http"):
        url = ""
    if not url and vid and source in ("youtube", "youtube_music"):
        url = f"https://www.youtube.com/watch?v={vid}"
    if not url:
        return None
    return {
        "id": f"{source}:{vid or url}",
        "source": source,
        "title": title,
        "artist": artist,
        "song": song,
        "duration": duration,
        "url": url,
    }


def build_variants(query: str):
    """The same request in a few shapes: as typed, in Latin, and with usual song suffixes."""
    base = " ".join(query.split())
    variants = [base]
    latin = to_latin(base)
    if latin.lower() != base.lower():
        variants.append(latin)
    variants.append(f"{base} official audio")
    variants.append(f"{base} lyrics")
    variants.append(f"{base} song")
    return variants[:5]


def _source_tasks(variant: str):
    encoded = urllib.parse.quote_plus(variant)
    return [
        ("youtube", f"ytsearch{SEARCH_LIMIT}:{variant}"),
        ("youtube_music", f"https://music.youtube.com/search?q={encoded}"),
        ("soundcloud", f"scsearch{SEARCH_LIMIT}:{variant}"),
    ]


def _run_search(query: str):
    cmd = YTDLP + [
        "-J", "--flat-playlist", "--no-warnings", "--ignore-errors",
        "--socket-timeout", "12", "--retries", "1",
    ] + _cookies_args() + [query]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=CALL_TIMEOUT)
    except Exception:
        return []
    if not proc.stdout.strip():
        return []
    try:
        data = json.loads(proc.stdout)
    except Exception:
        return []
    entries = data.get("entries") or []
    return [item for item in entries if isinstance(item, dict)]


def _is_variant(candidate: dict) -> bool:
    text = _norm(candidate.get("song") or "") + " " + _norm(candidate.get("title") or "")
    words = set(text.split())
    return any(word in words for word in VARIANT_WORDS)


def _score(candidate: dict, query_norm: str) -> float:
    text = _norm(candidate["artist"] + " " + candidate["song"])
    score = difflib.SequenceMatcher(None, text, query_norm).ratio() * 3.0
    if query_norm and query_norm in text:
        score += 1.0
    tokens = query_norm.split()
    if tokens:
        words = text.split()
        hits = sum(1 for token in tokens if token in words)
        score += 2.0 * hits / len(tokens)
    source = candidate["source"]
    if source in ("deezer", "itunes"):
        score -= 0.4  # a half minute preview comes after the whole track
    elif source in ("archive", "audius", "soundcloud", "web"):
        score += 0.3
    elif source == "youtube_music":
        score += 0.2
    if _is_variant(candidate):
        score -= 1.2  # the original first: remixes, covers and live versions after it
    return score


def _duration_class(duration, preview: bool = False) -> int:
    """Short songs first, then longer ones, then previews, then unknown and very long."""
    if preview:
        return 2
    if duration is None:
        return 3
    if duration < 20:
        return 5
    if duration <= 480:
        return 0
    if duration <= 900:
        return 1
    return 4


def _dedupe(candidates):
    kept, keys, texts = [], set(), []
    for candidate in candidates:
        key = _norm(candidate["artist"]) + "|" + _norm(candidate["song"])
        if key in keys:
            continue
        text = _norm(candidate["artist"] + " " + candidate["song"])
        if any(difflib.SequenceMatcher(None, text, seen).ratio() > 0.92 for seen in texts):
            continue
        keys.add(key)
        texts.append(text)
        kept.append(candidate)
    return kept


def _prepare(raw, base: str):
    query_norm = _norm(base)
    for candidate in raw:
        candidate["score"] = _score(candidate, query_norm)
    raw.sort(key=lambda c: (_duration_class(c.get("duration"), c.get("preview")), -c["score"]))
    return _dedupe(raw)


def _query_stages(base: str, artist=None, song=None):
    first = [base]
    latin = to_latin(base)
    if latin.lower() != base.lower():
        first.append(latin)
    stages = [first]

    extras = []
    if artist and song:
        extras += [song, artist, f"{song} {artist}"]
    elif " " in base:
        words = base.split()
        if len(words) >= 2:
            extras += [" ".join(words[:-1]), " ".join(words[1:])]
    if extras:
        stages.append(extras)
    return stages


def _collect(query: str, artist_hint: str = "", use_web: bool = False):
    """Everything every source knows about one query."""
    raw = []
    tasks = []
    for variant in build_variants(query):
        tasks.extend(_source_tasks(variant))

    pool = ThreadPoolExecutor(max_workers=18)
    direct_futures = [
        pool.submit(search_archive, query, 6, artist_hint),
        pool.submit(search_audius, query, 6, artist_hint),
        pool.submit(search_itunes, query, 10, artist_hint),
        pool.submit(search_deezer, query, 10, artist_hint),
    ]
    if use_web:
        # The music sites of Kazakhstan, Karakalpakstan and Uzbekistan: the rare songs live here.
        direct_futures += [
            pool.submit(search_kazmuz, query, 3, artist_hint),
            pool.submit(search_muzlem, query, 3, artist_hint),
            pool.submit(search_uzhits, query, 3, artist_hint),
            pool.submit(search_web_songs, query, 4, artist_hint),
        ]
    if artist_hint:
        # The artist's own catalogue in every place that keeps one.
        direct_futures += [
            pool.submit(search_audius_artist, artist_hint, 8),
            pool.submit(search_itunes_artist, artist_hint, 10),
            pool.submit(search_deezer_artist, artist_hint, 10),
        ]
    futures = {pool.submit(_run_search, task_query): source for source, task_query in tasks}
    deadline = time.time() + TOTAL_BUDGET
    try:
        for future in as_completed(futures, timeout=max(1.0, deadline - time.time())):
            source = futures[future]
            try:
                items = future.result()
            except Exception:
                continue
            for item in items:
                candidate = _entry(source, item)
                if candidate:
                    raw.append(candidate)
    except Exception:
        pass
    for future in direct_futures:
        try:
            raw.extend(future.result(timeout=max(2.0, deadline + 8 - time.time())))
        except Exception:
            continue
    pool.shutdown(wait=False, cancel_futures=True)
    return raw


def _corrections(base: str, artist=None, song=None, ranked=None):
    """Other spellings of the same request, taken from the catalogues and from what came back."""
    fixes = []
    lookup = f"{artist or ''} {song or ''}".strip() or base
    for item in musicbrainz_names(lookup)[:3]:
        if item["artist"] and item["song"]:
            fixes.append(f"{item['artist']} {item['song']}")
    for item in (ranked or [])[:3]:
        if item.get("artist") and item.get("song"):
            fixes.append(f"{item['artist']} {item['song']}")
    unique, seen = [], {_norm(base)}
    for fix in fixes:
        key = _norm(fix)
        if key and key not in seen:
            seen.add(key)
            unique.append(fix)
    return unique[:3]


def search_songs(query: str, artist=None, song=None, want: int = PLAYABLE_LIMIT):
    """Search every source, widen the query when little is found, and drop what cannot be sent."""
    base = " ".join(str(query).split())
    if not base:
        return []
    raw = []
    tried = set()

    def collect(queries, hint="", use_web=False):
        for index, one in enumerate(queries):
            key = _norm(one)
            if not key or key in tried:
                continue
            tried.add(key)
            raw.extend(_collect(one, hint, use_web and index == 0))
        return _prepare(raw, base)

    stages = _query_stages(base, artist, song)
    ranked = collect(stages[0], artist or "", use_web=True)
    for stage in stages[1:]:
        if len(ranked) >= want:
            break
        ranked = collect(stage, artist or "")

    playable = _keep_playable(ranked, want)
    if len(playable) < 3:
        fixes = _corrections(base, artist, song, ranked)
        if fixes:
            ranked = collect(fixes, artist or "")
            playable = _keep_playable(ranked, want)
    if not playable:
        google_found = search_google(f"{artist or ''} {song or ''}".strip() or base, artist_hint=artist or "")
        if google_found:
            raw.extend(google_found)
            playable = _keep_playable(_prepare(raw, base), want)
    return playable[:MAX_RESULTS]


def _probe_order(candidates):
    """Probe every source early: one that keeps failing must not eat the whole budget."""
    ordered = []
    for source in PROBE_ORDER:
        ordered.extend([item for item in candidates if item["source"] == source][:PROBE_PER_SOURCE])
    known = set(PROBE_ORDER)
    ordered.extend([item for item in candidates if item["source"] not in known][:PROBE_PER_SOURCE])
    return ordered


def _keep_playable(candidates, want: int = PLAYABLE_LIMIT, budget: float = PROBE_BUDGET):
    """Drop everything the bot could not download and send, so the list holds only real songs."""
    ordered = _probe_order(candidates)
    started = time.time()
    accepted = set()
    failures = {}
    pool = ThreadPoolExecutor(max_workers=PROBE_WORKERS)
    try:
        index = 0
        while index < len(ordered) and len(accepted) < want and time.time() - started < budget:
            batch = []
            while index < len(ordered) and len(batch) < PROBE_WORKERS:
                item = ordered[index]
                index += 1
                if failures.get(item["source"], 0) >= SOURCE_FAIL_LIMIT:
                    continue
                batch.append(item)
            if not batch:
                break
            futures = [(pool.submit(probe, item), item) for item in batch]
            for future, item in futures:
                try:
                    ok = future.result(timeout=max(3.0, budget - (time.time() - started)))
                except Exception:
                    ok = False
                if ok:
                    accepted.add(item["id"])
                else:
                    failures[item["source"]] = failures.get(item["source"], 0) + 1
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    return [item for item in candidates if item["id"] in accepted][:want]


def search_soundcloud(query: str, limit: int = 6):
    """SoundCloud only — the fallback when the chosen upload cannot be played."""
    base = " ".join(query.split())
    if not base:
        return []
    query_norm = _norm(base)
    raw = []
    for variant in build_variants(base)[:3]:
        for item in _run_search(f"scsearch{limit}:{variant}"):
            candidate = _entry("soundcloud", item)
            if candidate:
                raw.append(candidate)
    candidates = _dedupe(raw)
    for candidate in candidates:
        candidate["score"] = _score(candidate, query_norm)
    candidates.sort(key=lambda c: (_duration_class(c["duration"]), -c["score"]))
    return candidates[:12]
