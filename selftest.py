"""Self-check on a fresh machine: searches Kazakh, Russian and English queries, downloads one song, sends it to the admin.

Run it from the Actions tab (workflow "Self-test") or locally with `python selftest.py`.
"""

import time
from datetime import datetime, timezone
from pathlib import Path

import config
import storage
import tgapi
from audio import download_audio
from search import search_songs

QUERIES = ["Айгүл Іманбаева", "Кино группа крови", "Coldplay Yellow"]
REPORT = Path(__file__).resolve().parent / "selftest-report.txt"


def main():
    lines = []

    def out(text=""):
        print(text, flush=True)
        lines.append(str(text))

    def finish(ok):
        out("")
        out("RESULT: " + ("ALL OK" if ok else "HAS PROBLEMS"))
        REPORT.write_text("\n".join(lines) + "\n", encoding="utf-8")

    out(f"selftest at {datetime.now(timezone.utc).isoformat()}")

    me = tgapi.get_me()
    out(f"getMe: {me.get('username') if me else 'FAILED'}")
    ok = bool(me)

    for query in QUERIES:
        started = time.time()
        results = search_songs(query)
        took = time.time() - started
        out(f"\n[{query}] табылды: {len(results)} ({took:.1f} с)")
        if not results:
            ok = False
        for number, item in enumerate(results[:5], start=1):
            out(
                f"   {number}. {item['artist']} — {item['song']} "
                f"[{item['duration']}с, {item['source']}] {item['url']}"
            )

    nonsense = search_songs("зззқққ әәә жоқән")
    out(f"\n[бос сұраныс тексерісі] табылды: {len(nonsense)}")

    pick = None
    for item in search_songs(QUERIES[-1]):
        if item.get("duration") and 30 <= item["duration"] <= 300:
            pick = item
            break
    if pick is None:
        out("\nЖүктеуге ыңғайлы ән табылмады")
        ok = False
        finish(ok)
        return

    out(f"\nЖүктеу сынағы: {pick['artist']} — {pick['song']} ({pick['url']})")
    started = time.time()
    info = download_audio(pick)
    out(f"Жүктеу: {time.time() - started:.1f} с, нәтиже: {info.get('error') or 'ok'}")
    if info.get("error"):
        out("yt-dlp логы:\n" + (info.get("log") or "(бос)"))
        ok = False
        finish(ok)
        return

    out(f"MP3 өлшемі: {info['size'] / 1024 / 1024:.2f} МБ, мұқаба: {'бар' if info.get('thumbnail') else 'жоқ'}")

    if config.ADMIN_ID:
        sent = tgapi.send_audio(
            config.ADMIN_ID,
            audio_path=info["path"],
            thumb_path=info.get("thumbnail"),
            title=pick["song"],
            performer=pick["artist"],
            duration=pick.get("duration"),
            caption="🧪 Сынақ: бот жасап, жіберді",
        )
        out(f"sendAudio админге (id {config.ADMIN_ID}): {'жіберілді, message_id ' + str(sent.get('message_id')) if sent else 'ЖІБЕРІЛМЕДІ'}")
        if not sent:
            ok = False
            tgapi.send_message(config.ADMIN_ID, "Бот іске қосылды, бірақ сынақ әнді жібере алмады.")
    else:
        out("ADMIN_ID бос, хабарлама жіберілмеді")

    finish(ok)


if __name__ == "__main__":
    main()
