"""Self-check on a fresh machine: searches Kazakh, Russian and English queries, then plays the
whole song flow once — pick a song from a list, get the MP3, see the list disappear.

Run it from the Actions tab (workflow "Self-test") or locally with `python selftest.py`.
"""

import logging
import time
from datetime import datetime, timezone
from pathlib import Path

import config
import storage
import tgapi
import requests
from search import search_songs
from sources import (
    BROWSER_UA,
    search_audius_artist,
    search_deezer_artist,
    search_itunes_artist,
    search_web_songs,
)

import bot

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

    class Collector(logging.Handler):
        def emit(self, record):
            out("   [log] " + record.getMessage())

    logging.getLogger("bot").addHandler(Collector())
    logging.getLogger("bot").setLevel(logging.INFO)

    out(f"selftest at {datetime.now(timezone.utc).isoformat()}")

    me = tgapi.get_me()
    out(f"getMe: {me.get('username') if me else 'FAILED'}")
    ok = bool(me)
    found = {}

    for query in QUERIES:
        started = time.time()
        results = search_songs(query)
        found[query] = results
        took = time.time() - started
        out(f"\n[{query}] табылды: {len(results)} ({took:.1f} с)")
        if not results:
            ok = False
        by_source = {}
        for item in results:
            by_source[item["source"]] = by_source.get(item["source"], 0) + 1
        out("   дереккөздер: " + ", ".join(f"{name}={count}" for name, count in sorted(by_source.items())))
        for number, item in enumerate(results[:5], start=1):
            out(
                f"   {number}. {bot.button_label(item)} "
                f"[{item['duration']}с, {item['source']}] {item['url']}"
            )

    nonsense = search_songs("зззқққ әәә жоқән")
    out(f"\n[бос сұраныс тексерісі] табылды: {len(nonsense)}")

    if not config.ADMIN_ID:
        out("\nADMIN_ID бос, толық ағын сыналмады")
        ok = False
        finish(ok)
        return

    # The whole flow as a user sees it: pick a song from the list, get the MP3, lose the list.
    storage.init()

    parsed = bot.parse_artist_title("Кино — Группа крови")
    plain = bot.parse_artist_title("Кино группа крови")
    exact = bot.find_exact_song(found.get("Кино группа крови", []), parsed[0], parsed[1]) if parsed else None
    out(f"\nНақты сұраныс сынағы: «Кино — Группа крови» → "
        + (f"табылды: {exact['artist']} — {exact['song']}" if exact else "табылмады"))
    out(f"   бөлгішсіз «Кино группа крови» → "
        + ("нақты сұраныс деп танылды" if plain else "қарапайым іздеу (дұрыс)"))
    if not (parsed and not plain and exact):
        ok = False

    kino = bot.artist_songs(found.get("Кино группа крови", []), "Кино")
    out("   әншінің әндері сынағы («Кино — Жоқ ән аты»): "
        + (f"{len(kino)} ән, мысалы {bot.button_label(kino[0])}" if kino else "табылмады"))
    if not kino:
        ok = False

    catalogue = (search_itunes_artist("Кино", 5)
                 + search_deezer_artist("Кино", 5)
                 + search_audius_artist("Кино", 5))
    found_in = sorted({item["source"] for item in catalogue})
    out("   әнші каталогы сынағы («Кино»): "
        + (f"{len(catalogue)} ән ({', '.join(found_in)})" if catalogue else "табылмады"))
    if not catalogue:
        ok = False

    empty = search_web_songs("Айгүл Иманбаева Күзбен сырласу", 2)
    out("   ашық сайттар сынағы («Айгүл Иманбаева Күзбен сырласу»): "
        + (f"{len(empty)} сілтеме, мысалы {empty[0]['url']}" if empty else "табылмады"))
    if not empty:
        ok = False
        for engine, url, params in (
            ("duckduckgo", "https://html.duckduckgo.com/html/", {"q": "Айгүл Иманбаева Күзбен сырласу mp3"}),
            ("bing", "https://www.bing.com/search", {"q": "Айгүл Иманбаева Күзбен сырласу mp3"}),
            ("mojeek", "https://www.mojeek.com/search", {"q": "Айгүл Иманбаева Күзбен сырласу mp3"}),
            ("google", "https://www.google.com/search", {"q": "Айгүл Иманбаева Күзбен сырласу mp3"}),
        ):
            try:
                answer = requests.get(url, params=params, headers=BROWSER_UA, timeout=20)
                out(f"      {engine}: {answer.status_code}, {len(answer.text)} таңба, "
                    f"uddg={answer.text.count('uddg=')}, mp3={answer.text.count('.mp3')}, "
                    f"agugai={answer.text.count('agugai')}")
            except Exception as exc:
                out(f"      {engine}: қате {exc}")

    karakalpak = search_web_songs("Тимур Досжанов Qaraqalpaq", 2)
    out("   қарақалпақша сайттар сынағы («Тимур Досжанов Qaraqalpaq»): "
        + (f"{len(karakalpak)} сілтеме" if karakalpak else "табылмады"))
    if not karakalpak:
        ok = False

    uzbek = search_web_songs("Ozoda Nursaidova Farqi yo'q", 2)
    out("   өзбекше сайттар сынағы («Ozoda Nursaidova Farqi yo'q»): "
        + (f"{len(uzbek)} сілтеме" if uzbek else "табылмады"))
    if not uzbek:
        ok = False

    query = QUERIES[-1]
    results = found.get(query) or search_songs(query)
    index = next(
        (i for i, item in enumerate(results) if item.get("duration") and 30 <= item["duration"] <= 400),
        0,
    )
    chosen = results[index]
    out(f"\nТолық ағын сынағы: тізімнен {index + 1}-ән таңдалды — "
        f"{chosen['artist']} — {chosen['song']} [{chosen['source']}]")

    sid = storage.new_session(config.ADMIN_ID, query, results)
    list_message = tgapi.send_message(
        config.ADMIN_ID,
        "🧪 Сынақ тізімі: ән жіберілген соң бұл хабарлама өшуі керек",
    )
    list_id = list_message["message_id"] if list_message else None

    started = time.time()
    sent_ok = bot.send_song(config.ADMIN_ID, sid, index, list_id)
    out(f"   нәтиже: {'әнді жіберді' if sent_ok else 'ЖІБЕРМЕДІ'} ({time.time() - started:.1f} с)")
    if not sent_ok:
        ok = False

    if list_id:
        still_there = tgapi.edit_message_text(config.ADMIN_ID, list_id, "🧪 тізім әлі тұр ма?")
        out(f"   тізім хабарламасы: {'ӘЛІ ТҰР (өшірілмеді)' if still_there else 'өшірілді'}")
        if still_there:
            ok = False
            tgapi.delete_message(config.ADMIN_ID, list_id)
    else:
        out("   тізім хабарламасын жіберу сәтсіз болды")

    progress_id = bot._last_progress_id
    if progress_id:
        progress_there = tgapi.edit_message_text(config.ADMIN_ID, progress_id, "🧪 хабарлама әлі тұр ма?")
        out(f"   «{bot.PROGRESS_TEXT}» хабарламасы: {'ӘЛІ ТҰР (өшірілмеді)' if progress_there else 'өшірілді'}")
        if progress_there:
            ok = False
            tgapi.delete_message(config.ADMIN_ID, progress_id)
    else:
        out("   «Ән ізделіп жатыр... 🎵» хабарламасы шықпады")
        ok = False

    first = bot.claim_session(1, "selftest-sid")
    second = bot.claim_session(1, "selftest-sid")
    bot.release_session(1, "selftest-sid")
    out(f"   екінші басуды бұғаттау: бірінші басу={'қабылданды' if first else 'жоқ'}, "
        f"екінші басу={'қабылданды' if second else 'еленбейді'}")
    if not (first and not second):
        ok = False

    finish(ok)


if __name__ == "__main__":
    main()
