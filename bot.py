"""Auen — a Telegram music bot: finds a song by its title or artist and sends it back as an MP3."""

import difflib
import logging
import os
import re
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor

import config
import storage
import tgapi
from audio import download_audio
from search import _norm, search_songs, search_soundcloud
from sources import search_archive, search_audius
from tgapi import (
    answer_callback_query,
    delete_message,
    edit_message_text,
    send_audio,
    send_chat_action,
    send_message,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("bot")

SEARCH_HINT = "🔎 Іздеп жатырмын, сәл күте тұрыңыз..."
NOT_FOUND = "😔 Таба алмадым, атын сәл басқаша жазып көрші"
DOWNLOAD_FAILED = "😔 Бұл әнді жүктей алмадым. Басқа ән таңдап көрші, немесе атын басқаша жазып жібер."
DISABLED_TEXT = "⏸ Бот уақытша өшірілген. Кейінірек қайталап көрші."
SONG_TIME_BUDGET = 240
SHUTDOWN_GRACE = 100

WELCOME = (
    "Сәлем! Мен Auen 🎵 — ән іздейтін ботпын.\n\n"
    "Әннің атын немесе әншінің атын жаз — мен YouTube, YouTube Music және "
    "SoundCloud-тан іздеп, тізіммен көрсетемін. Ұнағанын таңдасаң, MP3 қылып жіберемін.\n\n"
    "Мысалы:\n• Айгүл Іманбаева\n• Кино — Группа крови\n• Coldplay Yellow\n\n"
    "/help — көмек"
)

HELP = (
    "🎵 Қалай қолдану керек:\n\n"
    "1. Әннің атын немесе әншінің атын жаз.\n"
    "2. Тізімнен керегін таңда.\n"
    "3. Бот әнді MP3 қылып жібереді — бірден тыңдай аласың.\n\n"
    "Әнді қазақша, орысша, ағылшынша жазсаң да болады.\n"
    "Тізім ұзын болса, «Келесі ▶» батырмасымен ары қарай жалғастыр.\n\n"
    "/myid — өз ID-іңді көру\n"
    "/admin — әкімші панелі"
)

_pool = None
_active = 0
_active_lock = threading.Lock()


def submit(fn, *args):
    global _active
    with _active_lock:
        _active += 1
    _pool.submit(_run_task, fn, args)


def _run_task(fn, args):
    global _active
    try:
        safe_run(fn, *args)
    finally:
        with _active_lock:
            _active -= 1


def active_handlers() -> int:
    with _active_lock:
        return _active


def safe_run(fn, *args):
    try:
        fn(*args)
    except Exception:
        log.error("handler %s failed:\n%s", getattr(fn, "__name__", fn), traceback.format_exc())


def is_admin(user_id) -> bool:
    return bool(config.ADMIN_ID) and user_id == config.ADMIN_ID


def kb(rows):
    return {"inline_keyboard": rows}


def fmt_duration(seconds) -> str:
    if not seconds:
        return ""
    minutes, secs = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


DISPLAY_NOISE = (
    "official", "officiel", "video", "audio", "lyrics", "lyric", "visualizer",
    "клип", "премьера", "premiere", "hd", "hq", "4k", "mv", "music video",
    "текст", "караоке", "karaoke", "mp3", "audio only", "жаңа ән",
)


def _display_clean(text: str) -> str:
    """Drop brackets and words that are not part of the name itself."""
    def drop(match):
        inner = match.group(0).lower()
        return " " if any(word in inner for word in DISPLAY_NOISE) else match.group(0)

    text = re.sub(r"[\(\[\{][^\)\]\}]*[\)\]\}]", drop, str(text or ""))
    text = re.sub(r"\s+", " ", text)
    return text.strip(" -–—|/,.!")


def _looks_like_uploader(name: str) -> bool:
    """«erz», «good_jooker», «Sh1no FF» — that is who uploaded the file, not the artist."""
    if not name:
        return True
    if "_" in name or any(ch.isdigit() for ch in name):
        return True
    words = name.split()
    return len(words) == 1 and name.isascii() and name.islower() and len(name) <= 14


def _strip_artist_from_song(song: str, artist: str) -> str:
    """«Төреғали Төреәлі - Ағама» must not become «Төреғали Төреәлі - Төреғали Төреәлі Ағама»."""
    if not song or not artist:
        return song
    song_norm, artist_norm = _norm(song), _norm(artist)
    if artist_norm and song_norm.startswith(artist_norm) and len(song) > len(artist):
        song = song[len(artist):].strip(" -–—|:,")
    elif artist_norm and song_norm.endswith(artist_norm) and len(song) > len(artist):
        song = song[: len(song) - len(artist)].strip(" -–—|:,")
    return song


def button_label(candidate: dict) -> str:
    """The button says exactly «Әнші - Ән»: no time, no uploader, nothing cut."""
    artist = _display_clean(candidate.get("artist") or "")
    song = _display_clean(candidate.get("song") or candidate.get("title") or "")
    if _looks_like_uploader(artist):
        artist = ""
    song = _strip_artist_from_song(song, artist)
    if not song:
        return artist or "Ән"
    return f"{artist} - {song}" if artist else song


# --- search results --------------------------------------------------------

def results_view(session: dict, page: int, header: str = None):
    results = session["results"]
    pages = max(1, (len(results) + config.PAGE_SIZE - 1) // config.PAGE_SIZE)
    page = max(0, min(page, pages - 1))
    start = page * config.PAGE_SIZE

    rows = []
    for offset, candidate in enumerate(results[start:start + config.PAGE_SIZE]):
        rows.append([{"text": button_label(candidate), "callback_data": f"s:{session['sid']}:{start + offset}"}])

    nav = []
    if page > 0:
        nav.append({"text": "◀ Артқа", "callback_data": f"p:{session['sid']}:{page - 1}"})
    nav.append({"text": f"{page + 1}/{pages}", "callback_data": "noop"})
    if page < pages - 1:
        nav.append({"text": "Келесі ▶", "callback_data": f"p:{session['sid']}:{page + 1}"})
    rows.append(nav)

    text = header or (
        f"🎵 «{session['query']}» бойынша табылған әндер: {len(results)}\nТыңдайтыныңды таңда 👇"
    )
    return text, kb(rows)


def do_search(chat_id, message_id, query: str, user_id):
    started = time.time()
    results = search_songs(query)
    if not results:
        time.sleep(2)
        results = search_songs(query)
    log.info("search «%s»: %d ән, %.1f с", query, len(results), time.time() - started)
    if not results:
        if message_id:
            edit_message_text(chat_id, message_id, NOT_FOUND)
        else:
            send_message(chat_id, NOT_FOUND)
        return
    sid = storage.new_session(chat_id, query, results)
    session = {"sid": sid, "query": query, "results": results}
    text, markup = results_view(session, 0)
    if not (message_id and edit_message_text(chat_id, message_id, text, markup)):
        send_message(chat_id, text, reply_markup=markup)


# --- an exact «artist — song» request ---------------------------------------

SEPARATORS = (" — ", " – ", " - ", " —", " –", " -", " | ", ": ")


def parse_artist_title(text: str):
    """«Әнші — ән аты» деп нақты жазғанын тану; олай болмаса None."""
    clean = " ".join(text.split())
    for separator in SEPARATORS:
        if separator in clean:
            artist, song = clean.split(separator, 1)
            artist, song = artist.strip(" -–—|:"), song.strip(" -–—|:")
            if 2 <= len(artist) <= 60 and 2 <= len(song) <= 80:
                return artist, song
    return None


def _artist_similar(first: str, second: str) -> bool:
    first, second = _norm(first), _norm(second)
    if not first or not second:
        return False
    if first == second or first in second or second in first:
        return True
    return difflib.SequenceMatcher(None, first, second).ratio() >= 0.8


def find_exact_song(results: list, artist: str, song: str):
    """The one candidate that is really this artist and this song, or None."""
    target = _norm(song)
    best, best_score = None, 0.0
    for candidate in results:
        score = _same_song(target, _norm(candidate["song"]))
        if score < 0.8 or not _artist_similar(artist, candidate.get("artist", "")):
            continue
        if score > best_score:
            best, best_score = candidate, score
    return best


NOT_FOUND_LINE = "Сіз жазған әнді таппадым, ол ән бұл қатарда жоқ"
CLOSE_LINE = "Сіздің әніңіз табылмады"


def find_similar_song(results: list, artist: str, song: str):
    """The closest song when the exact one is missing: same artist first, then a like title."""
    target = _norm(song)
    best, best_score = None, 0.0
    for candidate in results:
        title_score = _same_song(target, _norm(candidate["song"]))
        if _artist_similar(artist, candidate.get("artist", "")):
            score = 1.0 + title_score
        elif title_score >= 0.8:
            score = 0.5 + title_score
        else:
            continue
        if score > best_score:
            best, best_score = candidate, score
    return best


def do_exact_request(chat_id, message_id, artist: str, song: str, user_id):
    """The song was asked for by its exact name: send that one song, nothing else."""
    started = time.time()
    results = search_songs(f"{artist} {song}", artist=artist, song=song)
    best = find_exact_song(results, artist, song)
    log.info("exact «%s — %s»: %s (%.1f с)", artist, song,
             "табылды" if best else "табылмады", time.time() - started)

    if best:
        ordered = [best] + [item for item in results if item["id"] != best["id"]]
        sid = storage.new_session(chat_id, f"{artist} - {song}", ordered)
        send_song(chat_id, sid, 0, message_id)
        return

    # Not the exact song: say so, then send the closest one there is.
    others = [c for c in search_songs(artist, artist=artist)
              if _artist_similar(artist, c.get("artist", ""))]
    combined = results + [c for c in others if c["id"] not in {r["id"] for r in results}]
    similar = find_similar_song(combined, artist, song)
    if not similar:
        text = NOT_FOUND_LINE
        if message_id:
            edit_message_text(chat_id, message_id, text)
        else:
            send_message(chat_id, text)
        return

    note = f"{CLOSE_LINE}\n\nОған ұқсас ән: {button_label(similar)}"
    if message_id:
        edit_message_text(chat_id, message_id, note)
    else:
        send_message(chat_id, note)
    ordered = [similar] + [item for item in combined if item["id"] != similar["id"]]
    sid = storage.new_session(chat_id, f"{artist} - {song}", ordered)
    send_song(chat_id, sid, 0, None)


# --- sending the song ------------------------------------------------------

def _same_song(first: str, second: str) -> float:
    """How sure we are that two titles are the same song: 1.0 means certainly, 0 no."""
    if not first or not second:
        return 0.0
    if first == second:
        return 1.0
    ratio = difflib.SequenceMatcher(None, first, second).ratio()
    if first in second or second in first:
        # «yellow» and «yellow mbp edit» are one song, «yellow» and «yellow rose» are not
        extra = len(second.split()) - len(first.split()) if len(first) < len(second) else len(first.split()) - len(second.split())
        return ratio if extra <= 2 else ratio * 0.6
    return ratio


def fallback_candidates(candidate: dict, results: list, index: int):
    """What to try when the chosen upload cannot be downloaded: the same song everywhere else."""
    target = _norm(candidate["song"])
    artist = (candidate.get("artist") or "").strip()
    seen = {candidate["id"]}

    def ranked(pool):
        scored = []
        for other in pool or []:
            if other["id"] in seen:
                continue
            sure = _same_song(target, _norm(other["song"]))
            if sure >= 0.6:
                scored.append((sure, other))
        scored.sort(key=lambda pair: -pair[0])
        return [other for _sure, other in scored]

    # 1) the same song from the list the user is looking at; SoundCloud, Archive and
    #    Audius first because YouTube refuses to give its audio to a server.
    pools = [
        [other for other in results if other["source"] == source]
        for source in ("soundcloud", "archive", "audius", "youtube_music", "youtube")
    ]
    # 2) one clean search per source that needs no YouTube
    query = f"{artist} {candidate['song']}".strip() if artist else candidate["song"]
    pools += [search_soundcloud(query), search_archive(query), search_audius(query)]

    found = []
    for pool in pools:
        for other in ranked(pool):
            if len(found) >= 6:
                return found
            if other["id"] in seen:
                continue
            found.append(other)
            seen.add(other["id"])
    # 3) last resort: search again by the title alone, keeping only sources that download
    if len(found) < 6:
        for other in ranked([c for c in search_songs(candidate["song"])
                             if c["source"] in ("soundcloud", "archive", "audius")]):
            if len(found) >= 6:
                break
            found.append(other)
            seen.add(other["id"])
    return found[:6]


_claimed = {}
_claim_lock = threading.Lock()
CLAIM_SECONDS = 240
PROGRESS_TEXT = "Ән ізделіп жатыр... 🎵"
_last_progress_id = None


def claim_session(chat_id, sid: str) -> bool:
    """One tap is enough: after the first press every other press on this list is ignored."""
    key = f"{chat_id}:{sid}"
    now = time.time()
    with _claim_lock:
        for stale in [name for name, at in _claimed.items() if now - at > CLAIM_SECONDS]:
            _claimed.pop(stale, None)
        if key in _claimed:
            return False
        _claimed[key] = now
    return True


def release_session(chat_id, sid: str):
    with _claim_lock:
        _claimed.pop(f"{chat_id}:{sid}", None)


def start_progress(chat_id, list_message_id):
    """The list goes away and a short note takes its place until the song is sent."""
    global _last_progress_id
    if list_message_id:
        delete_message(chat_id, list_message_id)
    send_chat_action(chat_id, "upload_audio")
    progress = send_message(chat_id, PROGRESS_TEXT)
    _last_progress_id = progress["message_id"] if progress else None
    return _last_progress_id


def restore_list(chat_id, session: dict, sid: str, index: int, progress_message_id):
    """Nothing could be downloaded: the note goes away and the list comes back to choose again."""
    if progress_message_id:
        delete_message(chat_id, progress_message_id)
    view = {"sid": sid, "query": session.get("query", ""), "results": session["results"]}
    text, markup = results_view(view, index // config.PAGE_SIZE)
    send_message(chat_id, DOWNLOAD_FAILED + "\n\n" + text, reply_markup=markup)


def send_song(chat_id, sid: str, index: int, list_message_id=None) -> bool:
    """Send the chosen song as MP3. The list is replaced by a note and both are removed."""
    session = storage.get_session(sid)
    if not session or index >= len(session["results"]):
        if list_message_id:
            delete_message(chat_id, list_message_id)
        send_message(chat_id, "Бұл тізім ескірді. Ән атын қайта жазып жіберші.")
        return False
    results = session["results"]
    candidate = results[index]
    progress_id = start_progress(chat_id, list_message_id)

    try:
        attempts = [candidate] + fallback_candidates(candidate, results, index)
        started = time.time()
        for attempt in attempts:
            if time.time() - started > SONG_TIME_BUDGET:
                break
            cached = storage.cache_get(attempt["id"])
            if cached:
                sent = send_audio(
                    chat_id,
                    file_id=cached["file_id"],
                    title=attempt["song"] or attempt.get("title"),
                    performer=attempt.get("artist"),
                    duration=attempt.get("duration"),
                    caption=song_caption(attempt),
                )
                if sent:
                    finish_song(chat_id, progress_id, attempt)
                    return True

            send_chat_action(chat_id, "upload_audio")
            info = download_audio(attempt)
            if info.get("error"):
                log.info("download failed: %s [%s] (%s) %s", attempt["title"], attempt["source"],
                         info["error"], (info.get("log") or "")[:400])
                continue

            sent = send_audio(
                chat_id,
                audio_path=info["path"],
                thumb_path=info.get("thumbnail"),
                title=attempt["song"] or attempt.get("title"),
                performer=attempt.get("artist"),
                duration=attempt.get("duration"),
                caption=song_caption(attempt),
            )
            if sent:
                audio = sent.get("audio") or {}
                if audio.get("file_id"):
                    storage.cache_put(
                        attempt["id"], audio["file_id"], attempt.get("title"),
                        attempt.get("artist"), attempt.get("duration"),
                    )
                finish_song(chat_id, progress_id, attempt)
                return True

        restore_list(chat_id, session, sid, index, progress_id)
        return False
    finally:
        release_session(chat_id, sid)


def finish_song(chat_id, progress_message_id, candidate: dict):
    """The song is sent: the note goes away too, so only the music stays in the chat."""
    log.info("song sent: %s [%s]", candidate.get("title"), candidate.get("source"))
    if progress_message_id:
        delete_message(chat_id, progress_message_id)


def song_caption(candidate: dict) -> str:
    """Only «Әнші - Ән» under the audio: no time, no extra words."""
    artist = _display_clean(candidate.get("artist") or "")
    song = _display_clean(candidate.get("song") or candidate.get("title") or "")
    if _looks_like_uploader(artist):
        artist = ""
    song = _strip_artist_from_song(song, artist)
    return f"{artist} - {song}" if artist and song else (song or artist)


# --- admin panel -----------------------------------------------------------

def admin_menu_text() -> str:
    st = storage.stats()
    state = "қосулы ▶️" if storage.bot_enabled() else "өшірулі ⏸"
    return (
        "🛠 Админ панель\n\n"
        f"👥 Қолданушылар: {st['total']}\n"
        f"📅 Бүгін белсенді: {st['active_today']}\n"
        f"🎵 Барлық сұрау: {st['requests']}\n"
        f"💾 Кэште ән: {st['cached']}\n"
        f"Бот: {state}"
    )


def admin_menu_markup():
    toggle = "⏸ Ботты өшіру" if storage.bot_enabled() else "▶️ Ботты қосу"
    return kb([
        [{"text": "📊 Статистика", "callback_data": "adm:stats"},
         {"text": "👥 Қолданушылар", "callback_data": "adm:users:0"}],
        [{"text": "📢 Хабарлама жіберу", "callback_data": "adm:bcast"}],
        [{"text": toggle, "callback_data": "adm:toggle"}],
    ])


def admin_stats_text() -> str:
    st = storage.stats()
    state = "қосулы ▶️" if storage.bot_enabled() else "өшірулі ⏸"
    return (
        "📊 Статистика\n\n"
        f"👥 Барлық қолданушы: {st['total']}\n"
        f"🆕 Бүгін қосылған: {st['new_today']}\n"
        f"📅 Бүгін белсенді: {st['active_today']}\n"
        f"🗓 Аптада белсенді: {st['active_week']}\n"
        f"🎵 Барлық сұрау: {st['requests']}\n"
        f"💾 Кэште сақталған ән: {st['cached']}\n"
        f"Бот: {state}"
    )


def admin_users_view(page: int):
    per_page = 10
    total = storage.stats()["total"]
    pages = max(1, (total + per_page - 1) // per_page)
    page = max(0, min(page, pages - 1))
    rows_data = storage.list_users(page * per_page, per_page)
    lines = [f"👥 Қолданушылар: {total} (бет {page + 1}/{pages})\n"]
    for number, row in enumerate(rows_data, start=page * per_page + 1):
        name = row["first_name"] or "—"
        username = f" @{row['username']}" if row["username"] else ""
        last_seen = str(row["last_seen"] or "")[:16].replace("T", " ")
        lines.append(f"{number}. {name}{username}\n   id: {row['user_id']} · сұрау: {row['requests']} · {last_seen}")
    nav = []
    if page > 0:
        nav.append({"text": "◀", "callback_data": f"adm:users:{page - 1}"})
    nav.append({"text": f"{page + 1}/{pages}", "callback_data": "noop"})
    if page < pages - 1:
        nav.append({"text": "▶", "callback_data": f"adm:users:{page + 1}"})
    return "\n".join(lines), kb([nav, [{"text": "🛠 Артқа", "callback_data": "adm:menu"}]])


def broadcast(chat_id, text: str):
    user_ids = storage.all_user_ids()
    progress = send_message(chat_id, f"📢 Жіберіп жатырмын... 0/{len(user_ids)}")
    sent = failed = 0
    for number, user_id in enumerate(user_ids, start=1):
        if send_message(user_id, text):
            sent += 1
        else:
            failed += 1
        if number % 20 == 0 and progress:
            edit_message_text(chat_id, progress["message_id"], f"📢 Жіберіп жатырмын... {number}/{len(user_ids)}")
        time.sleep(0.05)
    result = f"✅ Хабарлама жіберілді.\nЖетті: {sent}\nЖетпеді: {failed}"
    if progress:
        edit_message_text(chat_id, progress["message_id"], result)
    else:
        send_message(chat_id, result)


def handle_admin(callback: dict, data: str):
    chat_id = callback["message"]["chat"]["id"]
    message_id = callback["message"]["message_id"]
    parts = data.split(":")

    if data == "adm:menu":
        edit_message_text(chat_id, message_id, admin_menu_text(), admin_menu_markup())
    elif data == "adm:stats":
        edit_message_text(chat_id, message_id, admin_stats_text(),
                          kb([[{"text": "🛠 Артқа", "callback_data": "adm:menu"}]]))
    elif data.startswith("adm:users"):
        page = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
        text, markup = admin_users_view(page)
        edit_message_text(chat_id, message_id, text, markup)
    elif data == "adm:bcast":
        storage.set_setting("adm_state", "bcast")
        edit_message_text(
            chat_id, message_id,
            "✍️ Барлық қолданушыға жіберілетін хабарламаны жаз.\nБолдырмау үшін /cancel",
            kb([[{"text": "🛠 Артқа", "callback_data": "adm:menu"}]]),
        )
    elif data == "adm:toggle":
        storage.set_bot_enabled(not storage.bot_enabled())
        edit_message_text(chat_id, message_id, admin_menu_text(), admin_menu_markup())


# --- updates ---------------------------------------------------------------

def handle_command(message: dict, text: str):
    chat_id = message["chat"]["id"]
    user_id = (message.get("from") or {}).get("id")
    cmd = text.split()[0].split("@")[0].lower()

    if cmd == "/start":
        send_message(chat_id, WELCOME)
    elif cmd == "/help":
        send_message(chat_id, HELP)
    elif cmd == "/myid":
        send_message(chat_id, f"Сенің ID: {user_id}")
    elif cmd == "/admin":
        if is_admin(user_id):
            send_message(chat_id, admin_menu_text(), reply_markup=admin_menu_markup())
        else:
            send_message(chat_id, "Бұл команда тек әкімшіге арналған.")
    elif cmd == "/cancel":
        storage.set_setting("adm_state", "")
        send_message(chat_id, "Болдырмадым.")
    else:
        send_message(chat_id, "🎵 Әннің атын немесе әншінің атын жазып жіберші.")


def handle_message(message: dict):
    chat_id = message["chat"]["id"]
    user = message.get("from") or {}
    user_id = user.get("id")
    text = (message.get("text") or "").strip()

    storage.upsert_user(user_id, user.get("username"), user.get("first_name"))

    if not text:
        if message["chat"].get("type") == "private":
            send_message(chat_id, "🎵 Әннің атын немесе әншінің атын жазып жіберші.")
        return

    if text.startswith("/"):
        handle_command(message, text)
        return

    if is_admin(user_id) and storage.get_setting("adm_state") == "bcast":
        storage.set_setting("adm_state", "")
        submit(broadcast, chat_id, text)
        return

    if not storage.bot_enabled() and not is_admin(user_id):
        send_message(chat_id, DISABLED_TEXT)
        return

    storage.inc_requests(user_id)
    log.info("request from %s: %s", user_id, text[:60])
    placeholder = send_message(chat_id, SEARCH_HINT)
    hint_id = placeholder["message_id"] if placeholder else None
    # Even when Telegram is slow and the hint cannot be sent, the search goes on.
    exact = parse_artist_title(text)
    if exact:
        submit(do_exact_request, chat_id, hint_id, exact[0], exact[1], user_id)
    else:
        submit(do_search, chat_id, hint_id, text, user_id)


def handle_callback(callback: dict):
    data = callback.get("data") or ""
    user = callback.get("from") or {}
    user_id = user.get("id")
    message = callback.get("message") or {}
    chat_id = (message.get("chat") or {}).get("id")
    message_id = message.get("message_id")

    storage.upsert_user(user_id, user.get("username"), user.get("first_name"))

    if data == "noop":
        answer_callback_query(callback["id"])
        return

    if data.startswith("s:"):
        parts = data.split(":")
        answer_callback_query(callback["id"], PROGRESS_TEXT)
        if len(parts) == 3 and parts[2].isdigit():
            # The first press takes the list; every press after it is ignored.
            if claim_session(chat_id, parts[1]):
                submit(send_song, chat_id, parts[1], int(parts[2]), message_id)
        return

    if data.startswith("p:"):
        parts = data.split(":")
        answer_callback_query(callback["id"])
        session = storage.get_session(parts[1]) if len(parts) == 3 else None
        if not session:
            send_message(chat_id, "Бұл тізім ескірді. Ән атын қайта жазып жіберші.")
            return
        session["sid"] = parts[1]
        text, markup = results_view(session, int(parts[2]) if parts[2].isdigit() else 0)
        edit_message_text(chat_id, message_id, text, markup)
        return

    if data.startswith("adm:"):
        answer_callback_query(callback["id"])
        if is_admin(user_id):
            handle_admin(callback, data)
        return

    answer_callback_query(callback["id"])


def handle_update(update: dict):
    if "callback_query" in update:
        handle_callback(update["callback_query"])
    elif "message" in update:
        handle_message(update["message"])


def main():
    global _pool
    storage.init()

    if not config.BOT_TOKEN:
        raise SystemExit("BOT_TOKEN бос: оны .env файлына жаз")

    _pool = ThreadPoolExecutor(max_workers=6)
    deadline = time.time() + config.MAX_RUNTIME_MIN * 60

    me = tgapi.get_me()
    if not me:
        raise SystemExit("Telegram токенді қабылдамады")
    log.info("started as @%s, working %.0f min", me.get("username"), config.MAX_RUNTIME_MIN)

    offset = int(storage.get_setting("update_offset", "0") or 0)
    while time.time() < deadline:
        updates = tgapi.get_updates(offset, timeout=config.POLL_TIMEOUT)
        for update in updates:
            offset = max(offset, int(update["update_id"]) + 1)
            storage.set_setting("update_offset", str(offset))
            submit(handle_update, update)
    log.info("runtime is over, waiting for %d running handlers", active_handlers())
    _pool.shutdown(wait=False)
    grace = time.time() + SHUTDOWN_GRACE
    while active_handlers() and time.time() < grace:
        time.sleep(1)
    log.info("stopped")
    # A stuck download thread must not keep the runner (and the next run) waiting.
    os._exit(0)


if __name__ == "__main__":
    main()
