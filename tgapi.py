"""A thin Telegram Bot API client on plain HTTPS, so nothing here depends on a wrapper library."""

import json
import logging
import time

import requests

from config import BOT_TOKEN

API = f"https://api.telegram.org/bot{BOT_TOKEN}"
_session = requests.Session()
_session.mount("https://", requests.adapters.HTTPAdapter(pool_connections=32, pool_maxsize=32))
log = logging.getLogger("tgapi")

MAX_TEXT = 4000


def _hide(text) -> str:
    text = str(text)
    return text.replace(BOT_TOKEN, "<token>") if BOT_TOKEN else text


def call(method: str, data=None, files_factory=None, timeout: int = 25, retries: int = 4):
    """Return the result on success, None on failure. Retries network errors and flood waits."""
    data = data or {}
    for attempt in range(1, retries + 1):
        files = files_factory() if files_factory else None
        try:
            resp = _session.post(f"{API}/{method}", data=data, files=files, timeout=timeout)
            payload = resp.json()
        except Exception as exc:
            log.warning("%s: %s", method, _hide(exc))
            time.sleep(1.0 * attempt)
            continue
        finally:
            if files:
                for value in files.values():
                    try:
                        value[1].close()
                    except Exception:
                        pass
        if payload.get("ok"):
            return payload.get("result")
        if resp.status_code == 429:
            wait = int((payload.get("parameters") or {}).get("retry_after", 3)) + 1
            time.sleep(min(wait, 60))
            continue
        log.warning("%s failed: %s", method, _hide(payload.get("description", "")))
        return None
    return None


# --- polling ---------------------------------------------------------------

def get_updates(offset: int, timeout: int = 25):
    try:
        resp = _session.get(
            f"{API}/getUpdates",
            params={"offset": offset, "timeout": timeout, "allowed_updates": json.dumps(["message", "callback_query"])},
            timeout=timeout + 20,
        )
        payload = resp.json()
    except Exception as exc:
        log.warning("getUpdates: %s", _hide(exc))
        time.sleep(3)
        return []
    if not payload.get("ok"):
        log.warning("getUpdates failed: %s", _hide(payload.get("description", "")))
        time.sleep(3)
        return []
    return payload.get("result") or []


def get_me():
    return call("getMe", timeout=20)


# --- messages --------------------------------------------------------------

def send_message(chat_id, text: str, reply_markup=None, reply_to=None):
    data = {"chat_id": str(chat_id), "text": text[:MAX_TEXT]}
    if reply_markup:
        data["reply_markup"] = json.dumps(reply_markup, ensure_ascii=False)
    if reply_to:
        data["reply_to_message_id"] = str(reply_to)
    return call("sendMessage", data=data)


def edit_message_text(chat_id, message_id, text: str, reply_markup=None):
    data = {"chat_id": str(chat_id), "message_id": str(message_id), "text": text[:MAX_TEXT]}
    if reply_markup:
        data["reply_markup"] = json.dumps(reply_markup, ensure_ascii=False)
    return call("editMessageText", data=data)


def answer_callback_query(callback_id, text=None, show_alert=False):
    data = {"callback_query_id": str(callback_id)}
    if text:
        data["text"] = text
        data["show_alert"] = "true" if show_alert else "false"
    return call("answerCallbackQuery", data=data)


def send_chat_action(chat_id, action: str = "upload_audio"):
    return call("sendChatAction", data={"chat_id": str(chat_id), "action": action}, timeout=20)


def delete_message(chat_id, message_id):
    return call("deleteMessage", data={"chat_id": str(chat_id), "message_id": str(message_id)}, timeout=20)


def send_audio(chat_id, file_id=None, audio_path=None, thumb_path=None, title=None,
               performer=None, duration=None, caption=None, reply_markup=None):
    """Send an audio either by its file_id or by uploading an mp3 from disk."""
    data = {"chat_id": str(chat_id)}
    if title:
        data["title"] = str(title)[:64]
    if performer:
        data["performer"] = str(performer)[:64]
    if duration:
        try:
            data["duration"] = str(int(duration))
        except (TypeError, ValueError):
            pass
    if caption:
        data["caption"] = str(caption)[:1000]
    if reply_markup:
        data["reply_markup"] = json.dumps(reply_markup, ensure_ascii=False)

    if file_id:
        data["audio"] = file_id
        return call("sendAudio", data=data)

    def make_files():
        files = {"audio": ("song.mp3", open(audio_path, "rb"))}
        if thumb_path:
            files["thumbnail"] = ("cover.jpg", open(thumb_path, "rb"))
        return files

    return call("sendAudio", data=data, files_factory=make_files, timeout=300)
