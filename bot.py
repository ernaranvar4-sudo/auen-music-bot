"""Auen — a Telegram music bot: finds a song by its title or artist and sends it back as an MP3."""

import difflib
import logging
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


def submit(fn, *args):
    _pool.submit(safe_run, fn, *args)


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


def button_label(candidate: dict) -> str:
    title = f"{candidate['artist']} — {candidate['song']}" if candidate.get("artist") else candidate["song"]
    title = " ".join(title.split())
    if len(title) > 38:
        title = title[:37] + "…"
    duration = fmt_duration(candidate.get("duration"))
    return f"{title} · {duration}" if duration else title


# --- search results --------------------------------------------------------

def results_view(session: dict, page: int):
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

    text = f"🎵 «{session['query']}» бойынша табылған әндер: {len(results)}\nТыңдайтыныңды таңда 👇"
    return text, kb(rows)


def do_search(chat_id, message_id, query: str, user_id):
    results = search_songs(query)
    if not results:
        time.sleep(2)
        results = search_songs(query)
    if not results:
        edit_message_text(chat_id, message_id, NOT_FOUND)
        return
    sid = storage.new_session(chat_id, query, results)
    session = {"sid": sid, "query": query, "results": results}
    text, markup = results_view(session, 0)
    if not edit_message_text(chat_id, message_id, text, markup):
        send_message(chat_id, text, reply_markup=markup)


# --- sending the song ------------------------------------------------------

def _same_song(first: str, second: str) -> bool:
    """«yellow» and «yellow mbp edit» are the same song; «yellow» and «fix you» are not."""
    if not first or not second:
        return False
    if first == second or first in second or second in first:
        return True
    return difflib.SequenceMatcher(None, first, second).ratio() >= 0.75


def fallback_candidates(candidate: dict, results: list, index: int):
    """What to try when the chosen upload cannot be downloaded: the same song everywhere else."""
    target = _norm(candidate["song"])
    artist = (candidate.get("artist") or "").strip()
    seen = {candidate["id"]}
    found = []

    def take(pool):
        for other in pool or []:
            if len(found) >= 6:
                return
            if other["id"] in seen or not _same_song(target, _norm(other["song"])):
                continue
            found.append(other)
            seen.add(other["id"])

    # 1) the same song from the list the user is looking at; SoundCloud, Archive and
    #    Audius first because YouTube refuses to give its audio to a server.
    for source in ("soundcloud", "archive", "audius", "youtube_music", "youtube"):
        take([other for other in results if other["source"] == source])

    query = f"{artist} {candidate['song']}".strip() if artist else candidate["song"]
    # 2) one clean search per source that needs no YouTube
    take(search_soundcloud(query))
    take(search_archive(query))
    take(search_audius(query))
    # 3) last resort: search again by the title alone, keeping only sources that download
    if len(found) < 6:
        take([c for c in search_songs(candidate["song"]) if c["source"] in ("soundcloud", "archive", "audius")])
    return found[:6]


def send_song(chat_id, sid: str, index: int, list_message_id=None) -> bool:
    """Send the chosen song as MP3. On success the search list message is removed."""
    session = storage.get_session(sid)
    if not session or index >= len(session["results"]):
        send_message(chat_id, "Бұл тізім ескірді. Ән атын қайта жазып жіберші.")
        return False
    results = session["results"]
    candidate = results[index]

    attempts = [candidate] + fallback_candidates(candidate, results, index)
    for attempt in attempts:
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
                finish_song(chat_id, list_message_id, attempt)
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
            finish_song(chat_id, list_message_id, attempt)
            return True

    send_message(chat_id, DOWNLOAD_FAILED)
    return False


def finish_song(chat_id, list_message_id, candidate: dict):
    """The song is sent: take the list away so only the music stays in the chat."""
    log.info("song sent: %s [%s]", candidate.get("title"), candidate.get("source"))
    if list_message_id:
        delete_message(chat_id, list_message_id)


def song_caption(candidate: dict) -> str:
    artist = (candidate.get("artist") or "").strip()
    song = (candidate.get("song") or candidate.get("title") or "").strip()
    duration = fmt_duration(candidate.get("duration"))
    line = f"🎵 {artist} — {song}" if artist else f"🎵 {song}"
    return f"{line}\n⏱ {duration}" if duration else line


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
    placeholder = send_message(chat_id, SEARCH_HINT)
    if not placeholder:
        return
    submit(do_search, chat_id, placeholder["message_id"], text, user_id)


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
        answer_callback_query(callback["id"], "⏳ Жүктеп жатырмын...")
        if len(parts) == 3 and parts[2].isdigit():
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

    _pool = ThreadPoolExecutor(max_workers=4)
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
            _pool.submit(safe_run, handle_update, update)
    log.info("runtime is over, waiting for running handlers")
    _pool.shutdown(wait=True)
    log.info("stopped")


if __name__ == "__main__":
    main()
