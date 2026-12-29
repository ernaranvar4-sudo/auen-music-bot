"""SQLite store: users, the audio cache, search sessions and bot settings."""

import json
import secrets
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone

from config import DATA_DIR, DB_PATH

_lock = threading.Lock()
_conn = None


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def init() -> None:
    global _conn
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    _conn = sqlite3.connect(DB_PATH, check_same_thread=False, timeout=30)
    _conn.row_factory = sqlite3.Row
    with _lock:
        _conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id    INTEGER PRIMARY KEY,
                username   TEXT,
                first_name TEXT,
                joined_at  TEXT,
                last_seen  TEXT,
                requests   INTEGER DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS audio_cache (
                key        TEXT PRIMARY KEY,
                file_id    TEXT NOT NULL,
                title      TEXT,
                artist     TEXT,
                duration   INTEGER,
                created_at TEXT
            );
            CREATE TABLE IF NOT EXISTS sessions (
                sid        TEXT PRIMARY KEY,
                chat_id    INTEGER,
                payload    TEXT,
                created_ts REAL
            );
            CREATE TABLE IF NOT EXISTS settings (
                key   TEXT PRIMARY KEY,
                value TEXT
            );
            """
        )
        _conn.commit()


def _run(sql, params=()):
    with _lock:
        cur = _conn.execute(sql, params)
        _conn.commit()
        return cur


def _all(sql, params=()):
    with _lock:
        return _conn.execute(sql, params).fetchall()


# --- users -----------------------------------------------------------------

def upsert_user(user_id, username=None, first_name=None) -> None:
    if not user_id:
        return
    ts = now_iso()
    _run(
        """INSERT INTO users (user_id, username, first_name, joined_at, last_seen)
           VALUES (?, ?, ?, ?, ?)
           ON CONFLICT(user_id) DO UPDATE SET
             username = excluded.username,
             first_name = excluded.first_name,
             last_seen = excluded.last_seen""",
        (user_id, username, first_name, ts, ts),
    )


def inc_requests(user_id) -> None:
    if user_id:
        _run("UPDATE users SET requests = requests + 1 WHERE user_id = ?", (user_id,))


def list_users(offset: int, limit: int):
    return _all(
        "SELECT * FROM users ORDER BY last_seen DESC LIMIT ? OFFSET ?",
        (limit, offset),
    )


def all_user_ids():
    return [row["user_id"] for row in _all("SELECT user_id FROM users")]


def stats() -> dict:
    today = datetime.now(timezone.utc).date().isoformat()
    week_ago = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat(timespec="seconds")
    rows = _all("SELECT COUNT(*) AS c FROM users")
    total = rows[0]["c"]
    new_today = _all("SELECT COUNT(*) AS c FROM users WHERE joined_at >= ?", (today,))[0]["c"]
    active_today = _all("SELECT COUNT(*) AS c FROM users WHERE last_seen >= ?", (today,))[0]["c"]
    active_week = _all("SELECT COUNT(*) AS c FROM users WHERE last_seen >= ?", (week_ago,))[0]["c"]
    requests = _all("SELECT COALESCE(SUM(requests), 0) AS c FROM users")[0]["c"]
    cached = _all("SELECT COUNT(*) AS c FROM audio_cache")[0]["c"]
    return {
        "total": total,
        "new_today": new_today,
        "active_today": active_today,
        "active_week": active_week,
        "requests": requests,
        "cached": cached,
    }


# --- settings --------------------------------------------------------------

def get_setting(key: str, default=None):
    rows = _all("SELECT value FROM settings WHERE key = ?", (key,))
    return rows[0]["value"] if rows else default


def set_setting(key: str, value) -> None:
    _run(
        """INSERT INTO settings (key, value) VALUES (?, ?)
           ON CONFLICT(key) DO UPDATE SET value = excluded.value""",
        (key, str(value)),
    )


def bot_enabled() -> bool:
    return (get_setting("enabled", "1") or "1") == "1"


def set_bot_enabled(flag: bool) -> None:
    set_setting("enabled", "1" if flag else "0")


# --- audio cache -----------------------------------------------------------

def cache_get(key: str):
    rows = _all("SELECT * FROM audio_cache WHERE key = ?", (key,))
    return dict(rows[0]) if rows else None


def cache_put(key: str, file_id: str, title, artist, duration) -> None:
    _run(
        """INSERT INTO audio_cache (key, file_id, title, artist, duration, created_at)
           VALUES (?, ?, ?, ?, ?, ?)
           ON CONFLICT(key) DO UPDATE SET
             file_id = excluded.file_id,
             title = excluded.title,
             artist = excluded.artist,
             duration = excluded.duration""",
        (key, file_id, title, artist, duration, now_iso()),
    )


# --- search sessions -------------------------------------------------------

def new_session(chat_id, query: str, results: list) -> str:
    sid = secrets.token_hex(4)
    _run("DELETE FROM sessions WHERE created_ts < ?", (time.time() - 86400,))
    _run(
        "INSERT INTO sessions (sid, chat_id, payload, created_ts) VALUES (?, ?, ?, ?)",
        (sid, chat_id, json.dumps({"query": query, "results": results}, ensure_ascii=False), time.time()),
    )
    return sid


def get_session(sid: str):
    rows = _all("SELECT payload FROM sessions WHERE sid = ?", (sid,))
    if not rows:
        return None
    try:
        return json.loads(rows[0]["payload"])
    except Exception:
        return None
