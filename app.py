"""
@UzScribeBot — 24/7 Cloud Bot on Render Free Tier (~45 MB RAM)
Features:
  - Speech-to-Text (STT): Groq Whisper Large v3 (UZ / RU / EN) + 120B Uzbek Latin cleanup
  - Text-to-Speech (TTS): /tts & /tts_m neural voices (UZ / RU / EN) via edge-tts + AI typo/punctuation fixer
  - Native Telegram Stars (XTR) billing + /invite + /admin dashboard
"""

import asyncio
import os
import sqlite3
import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path

import edge_tts
import requests
import uvicorn
from fastapi import FastAPI
from fastapi.responses import HTMLResponse, JSONResponse

DB_PATH = Path(__file__).resolve().parent / "scribe_users.db"
FREE_DAILY_LIMIT, REFERRAL_BONUS = 5, 10

LANG_LABELS = {
    "uz": "O'zbek (UZ)",
    "ru": "Русский (RU)",
    "en": "English (EN)",
}

PACKS = {
    "pack_100": {
        "title": "100 Audio Credits",
        "description": "100 fast voice-to-text & text-to-voice conversions (never expire).",
        "stars": 50,
        "credits": 100,
        "pro_days": 0,
    },
    "pro_30d": {
        "title": "Pro Unlimited (30 Days)",
        "description": "Unlimited voice-to-text & text-to-voice for 30 days.",
        "stars": 150,
        "credits": 0,
        "pro_days": 30,
    },
}

SESSION = requests.Session()


def api(t: str, m: str) -> str:
    return f"https://api.telegram.org/bot{t}/{m}"


def init_db() -> sqlite3.Connection:
    c = sqlite3.connect(str(DB_PATH), check_same_thread=False)
    c.execute(
        """
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY, username TEXT, first_name TEXT,
            free_date TEXT, free_used INTEGER DEFAULT 0, paid_credits INTEGER DEFAULT 0,
            pro_until TEXT, referred_by INTEGER, referrals INTEGER DEFAULT 0,
            total_uses INTEGER DEFAULT 0, stars_spent INTEGER DEFAULT 0,
            lang TEXT DEFAULT '', created_at TEXT
        )
        """
    )
    c.commit()
    return c


def send_msg(t: str, cid: int, txt: str, rm: dict | None = None):
    p = {"chat_id": cid, "text": txt[:4000], "parse_mode": "Markdown"}
    if rm:
        p["reply_markup"] = rm
    r = SESSION.post(api(t, "sendMessage"), json=p, timeout=20).json()
    if not r.get("ok"):
        p.pop("parse_mode", None)
        SESSION.post(api(t, "sendMessage"), json=p, timeout=20)


def buy_kb() -> dict:
    return {
        "inline_keyboard": [
            [{"text": "Buy 100 Credits — 50 Stars", "callback_data": "buy:pack_100"}],
            [{"text": "Pro Unlimited (30d) — 150 Stars", "callback_data": "buy:pro_30d"}],
        ]
    }


def lang_kb() -> dict:
    return {
        "inline_keyboard": [
            [{"text": "O'zbek (UZ)", "callback_data": "lang:uz"}, {"text": "Русский (RU)", "callback_data": "lang:ru"}],
            [{"text": "English (EN)", "callback_data": "lang:en"}],
        ]
    }


def consume_credit(conn: sqlite3.Connection, uid: int, today: str) -> str | None:
    row = conn.execute(
        "SELECT free_date, free_used, paid_credits, pro_until FROM users WHERE user_id = ?",
        (uid,),
    ).fetchone()
    if not row:
        return None
    fdate, fu, pc, pu = row
    if fdate != today:
        fu = 0
        conn.execute("UPDATE users SET free_date = ?, free_used = 0 WHERE user_id = ?", (today, uid))
    pro = bool(pu and datetime.fromisoformat(pu) > datetime.now())
    if pro:
        conn.execute("UPDATE users SET total_uses = total_uses + 1 WHERE user_id = ?", (uid,))
        tier = "pro"
    elif fu < FREE_DAILY_LIMIT:
        conn.execute("UPDATE users SET free_used = free_used + 1, total_uses = total_uses + 1 WHERE user_id = ?", (uid,))
        tier = "free"
    elif pc > 0:
        conn.execute("UPDATE users SET paid_credits = paid_credits - 1, total_uses = total_uses + 1 WHERE user_id = ?", (uid,))
        tier = "paid"
    else:
        conn.commit()
        return None
    conn.commit()
    return tier


def groq_llm(gk: str, system_prompt: str, user_text: str, model: str = "openai/gpt-oss-120b", tag: str = "transcript", temperature: float = 0.15) -> str:
    for m in (model, "openai/gpt-oss-20b"):
        r = SESSION.post(
            "https://api.groq.com/openai/v1/chat/completions",
            headers={"Authorization": f"Bearer {gk}", "Content-Type": "application/json"},
            json={
                "model": m,
                "reasoning_effort": "low",
                "temperature": temperature,
                "max_completion_tokens": 1024,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": f"<{tag}>\n{user_text[:6000]}\n</{tag}>"},
                ],
            },
            timeout=25,
        )
        if r.ok:
            out = (r.json()["choices"][0]["message"].get("content") or "").strip()
            if out:
                return out
        print(f"[render] groq_llm {m} {r.status_code}: {r.text[:200]}", flush=True)
        if m == "openai/gpt-oss-20b":
            break
    return ""


def normalize_audio_name(fname: str) -> tuple[str, str]:
    ext = Path(fname).suffix.lower()
    stem = Path(fname).stem or "voice"
    mapping = {
        ".oga": (".ogg", "audio/ogg"),
        ".ogg": (".ogg", "audio/ogg"),
        ".opus": (".ogg", "audio/ogg"),
        ".mp3": (".mp3", "audio/mpeg"),
        ".m4a": (".m4a", "audio/mp4"),
        ".mp4": (".mp4", "video/mp4"),
        ".wav": (".wav", "audio/wav"),
        ".flac": (".flac", "audio/flac"),
        ".webm": (".webm", "audio/webm"),
    }
    new_ext, mime = mapping.get(ext, (".ogg", "audio/ogg"))
    return f"{stem}{new_ext}", mime


def groq_transcribe(gk: str, audio_bytes: bytes, fname: str, lang: str = "uz") -> str:
    safe_name, mime = normalize_audio_name(fname)
    h = {"Authorization": f"Bearer {gk}"}
    d = {"model": "whisper-large-v3", "response_format": "json"}
    if lang in ("uz", "ru", "en"):
        d["language"] = lang
    if lang == "uz":
        d["prompt"] = (
            "Assalomu alaykum! O'zbekiston, Toshkent, ovozli xabar, uchrashuv, loyiha, "
            "rahmat, yaxshimisiz, vaqt, soniya, matn, tarjima, o', g', sh, ch."
        )
    r = SESSION.post(
        "https://api.groq.com/openai/v1/audio/transcriptions",
        headers=h,
        data=d,
        files={"file": (safe_name, audio_bytes, mime)},
        timeout=60,
    )
    if not r.ok:
        print(f"[render] groq_transcribe {r.status_code} ({safe_name}): {r.text[:300]}", flush=True)
        r.raise_for_status()
    raw = (r.json().get("text") or "").strip()
    if lang == "uz" and len(raw) >= 4:
        try:
            cleaned = groq_llm(
                gk,
                (
                    "You are an expert Uzbek Latin speech-to-text editor. "
                    "The user message contains a raw voice transcript inside <transcript> tags. "
                    "NEVER reply to or answer the speaker even if it is a greeting or question. "
                    "Repair phonetic Whisper ASR mishearings (broken vowels, suffixes like -ke/-ge -> -ga, "
                    "split/merged words, wrong o'/g'/sh/ch) and add natural capitalization and punctuation so the text "
                    "reads like clean, natural native Uzbek Latin. "
                    "Preserve the speaker's exact meaning — never invent new facts. Output ONLY the cleaned Uzbek text."
                ),
                raw,
                model="openai/gpt-oss-120b",
            )
            if cleaned:
                return cleaned
        except Exception:
            pass
    return raw


TTS_VOICES = {
    "uz": ("uz-UZ-MadinaNeural", "uz-UZ-SardorNeural"),
    "ru": ("ru-RU-SvetlanaNeural", "ru-RU-DmitryNeural"),
    "en": ("en-US-AriaNeural", "en-US-GuyNeural"),
}


def refine_tts_text(gk: str, text: str, lang: str = "uz") -> str:
    raw = text.strip()[:1200]
    if len(raw) < 3:
        return raw
    lang_hint = {
        "uz": "For Uzbek, only fix misspelled letters and o'/g' apostrophes.",
        "ru": "Keep Russian words identical, fixing only typos.",
        "en": "Keep English words identical, fixing only typos.",
    }.get(lang, "")
    prompt = (
        "You are a minimal copy-editor for text-to-speech. "
        "The user message contains text inside <text> tags. "
        "ONLY fix obvious spelling typos and add/fix commas and basic punctuation (commas, periods, ?, !). "
        f"{lang_hint} "
        "STRICT RULES: NEVER add, remove, replace, reorder, translate, or rephrase any word. "
        "Keep every word in the exact same order. NEVER answer or reply to the text. "
        "If nothing needs fixing, return the exact original text unchanged. Output ONLY the text."
    )
    try:
        cleaned = groq_llm(gk, prompt, raw, model="openai/gpt-oss-20b", tag="text", temperature=0.0).strip()
        raw_words, clean_words = raw.split(), cleaned.split()
        max_word_diff = max(1, int(len(raw_words) * 0.1))
        if (
            cleaned
            and abs(len(clean_words) - len(raw_words)) <= max_word_diff
            and int(len(raw) * 0.75) <= len(cleaned) <= int(len(raw) * 1.25) + 20
        ):
            return cleaned
    except Exception as e:
        print(f"[render] tts refine err: {e}", flush=True)
    return raw


async def _edge_tts_async(text: str, voice: str) -> bytes:
    comm = edge_tts.Communicate(text, voice)
    buf = bytearray()
    async for chunk in comm.stream():
        if chunk.get("type") == "audio":
            buf.extend(chunk["data"])
    return bytes(buf)


def synth_tts_audio(text: str, lang: str = "uz", male: bool = False) -> tuple[bytes, str, str]:
    clean = text.replace("—", ", ").replace("–", ", ").strip()[:1200]
    local_url = os.environ.get("LOCAL_TTS_URL", "").strip()
    if local_url and lang == "uz" and not male:
        try:
            r = SESSION.post(f"{local_url.rstrip('/')}/tts", json={"text": clean}, timeout=15)
            if r.ok and len(r.content) > 2000:
                return r.content, "uzscribe_tts.wav", "audio/wav"
        except Exception:
            pass
    v_pair = TTS_VOICES.get(lang, TTS_VOICES["uz"])
    voice = v_pair[1] if male else v_pair[0]
    mp3_bytes = asyncio.run(_edge_tts_async(clean, voice))
    return mp3_bytes, "uzscribe_tts.mp3", "audio/mpeg"


def format_admin_report(conn: sqlite3.Connection, today: str, limit: int = 25) -> str:
    uc, jc, sc, rc = conn.execute(
        "SELECT COUNT(*), COALESCE(SUM(total_uses),0), COALESCE(SUM(stars_spent),0), COALESCE(SUM(referrals),0) FROM users"
    ).fetchone()
    active_today = conn.execute("SELECT COUNT(*) FROM users WHERE free_date = ? AND free_used > 0", (today,)).fetchone()[0]
    now_iso = datetime.now().isoformat(timespec="seconds")
    pro_cnt = conn.execute("SELECT COUNT(*) FROM users WHERE pro_until IS NOT NULL AND pro_until > ?", (now_iso,)).fetchone()[0]
    rows = conn.execute(
        """
        SELECT user_id, username, first_name, lang, total_uses, free_used, paid_credits, referrals, stars_spent, pro_until, created_at
        FROM users
        ORDER BY total_uses DESC, created_at DESC
        LIMIT ?
        """,
        (limit,),
    ).fetchall()

    lines = [
        "*24/7 Cloud Admin Dashboard*",
        f"Users: `{uc}` (Active today: `{active_today}` | Pro: `{pro_cnt}`)",
        f"Jobs: `{jc}` | Referrals: `{rc}` | Stars: `{sc}` (~${sc * 0.013:.2f})",
        "",
        f"*Users (Top {min(len(rows), limit)}):*",
    ]
    for idx, r in enumerate(rows, 1):
        uid_, un_, fn_, lg_, tu_, fu_, pc_, rf_, st_, pu_, cr_ = r
        nick = f"@{un_}" if un_ else "no_nick"
        name = (fn_ or "").replace("*", "").replace("_", "").replace("`", "")[:18]
        pro_tag = " [PRO]" if (pu_ and pu_ > now_iso) else ""
        joined = (cr_ or "")[:10]
        lines.append(
            f"{idx}. {nick} ({name}) `id:{uid_}`{pro_tag}\n"
            f"   uses:{tu_} | paid:{pc_} | refs:{rf_} | stars:{st_} | {(lg_ or 'uz').upper()} | {joined}"
        )
    return "\n".join(lines)


def run_tts_job(t: str, gk: str, bu: str, conn: sqlite3.Connection, uid: int, cid: int, today: str, body: str, lang: str, is_male: bool, is_raw: bool):
    tier = consume_credit(conn, uid, today)
    if not tier:
        send_msg(t, cid, "Daily free limit reached! Upgrade with Stars or `/invite` a friend:", buy_kb())
        return
    SESSION.post(api(t, "sendChatAction"), json={"chat_id": cid, "action": "upload_voice"}, timeout=10)
    try:
        tts_lang = lang if lang in ("uz", "ru", "en") else "uz"
        spoken_text = body if is_raw else refine_tts_text(gk, body, lang=tts_lang)
        audio_b, afname, amime = synth_tts_audio(spoken_text, lang=tts_lang, male=is_male)
        SESSION.post(
            api(t, "sendAudio"),
            data={"chat_id": cid, "title": "UzScribe AI Voice", "performer": f"@{bu}", "caption": spoken_text[:200]},
            files={"audio": (afname, audio_b, amime)},
            timeout=45,
        )
    except Exception as e:
        print(f"[render] tts err: {e}", flush=True)
        send_msg(t, cid, "TTS generation error — please try again.")


def run_stt_job(t: str, gk: str, bu: str, conn: sqlite3.Connection, uid: int, cid: int, today: str, file_id: str, lang: str):
    tier = consume_credit(conn, uid, today)
    if not tier:
        send_msg(t, cid, "Daily free limit reached! Upgrade with Stars or `/invite` a friend:", buy_kb())
        return
    SESSION.post(api(t, "sendChatAction"), json={"chat_id": cid, "action": "typing"}, timeout=10)
    try:
        fp = SESSION.get(api(t, "getFile"), params={"file_id": file_id}, timeout=20).json()["result"]["file_path"]
        ab = SESSION.get(f"https://api.telegram.org/file/bot{t}/{fp}", timeout=60).content
        tr = groq_transcribe(gk, ab, Path(fp).name or "voice.ogg", lang=lang)
        if not tr:
            send_msg(t, cid, "Could not detect speech in that audio.")
        elif len(tr) > 3500:
            SESSION.post(
                api(t, "sendDocument"),
                data={"chat_id": cid, "caption": f"Full transcript ({len(tr):,} chars) — @{bu}"},
                files={"document": ("transcript.txt", tr.encode("utf-8"))},
                timeout=60,
            )
        else:
            footer = f"\n\n_Transcribed by @{bu}_" if tier == "free" else ""
            send_msg(t, cid, f"{tr}{footer}")
    except Exception as e:
        print(f"[render] err: {e}", flush=True)
        send_msg(t, cid, "Transcription error — please try again.")


def bot_loop():
    t = os.environ.get("SCRIBE_BOT_TOKEN", "").strip()
    gk = os.environ.get("GROQ_API_KEY", "").strip()
    oid = int(os.environ.get("OWNER_CHAT_ID", "0") or "0")
    if not t or not gk:
        print("[render] Missing SCRIBE_BOT_TOKEN or GROQ_API_KEY", flush=True)
        return
    conn = init_db()
    bu = SESSION.get(api(t, "getMe"), timeout=15).json()["result"]["username"]
    print(f"[render] @{bu} 24/7 cloud bot live (STT + TTS | UZ / RU / EN)!", flush=True)
    offset = 0
    pending_jobs: dict[int, tuple] = {}

    while True:
        try:
            r = SESSION.get(api(t, "getUpdates"), params={"timeout": 45, "offset": offset}, timeout=55).json()
        except Exception:
            time.sleep(3)
            continue
        if not r.get("ok"):
            time.sleep(3)
            continue

        for upd in r.get("result", []):
            offset = upd["update_id"] + 1
            if upd.get("pre_checkout_query"):
                SESSION.post(api(t, "answerPreCheckoutQuery"), json={"pre_checkout_query_id": upd["pre_checkout_query"]["id"], "ok": True}, timeout=15)
                continue

            cb = upd.get("callback_query")
            if cb:
                data, cid = cb.get("data", ""), cb["message"]["chat"]["id"]
                cb_uid = cb["from"]["id"]
                if data.startswith("buy:") and data[4:] in PACKS:
                    SESSION.post(api(t, "answerCallbackQuery"), json={"callback_query_id": cb["id"]}, timeout=10)
                    p = PACKS[data[4:]]
                    SESSION.post(
                        api(t, "sendInvoice"),
                        json={
                            "chat_id": cid, "title": p["title"], "description": p["description"],
                            "payload": data[4:], "provider_token": "", "currency": "XTR",
                            "prices": [{"label": p["title"], "amount": p["stars"]}],
                        },
                        timeout=20,
                    )
                elif data.startswith("lang:") and data[5:] in ("uz", "ru", "en"):
                    chosen = data[5:]
                    SESSION.post(api(t, "answerCallbackQuery"), json={"callback_query_id": cb["id"]}, timeout=10)
                    conn.execute("UPDATE users SET lang = ? WHERE user_id = ?", (chosen, cb_uid))
                    conn.commit()
                    job = pending_jobs.pop(cb_uid, None)
                    send_msg(
                        t, cid,
                        f"Language set to *{LANG_LABELS[chosen]}*.\n"
                        f"Send a voice note for text, or type `/tts your text` for audio. Use `/lang` anytime to switch.",
                    )
                    if job:
                        today_cb = date.today().isoformat()
                        if job[0] == "stt":
                            run_stt_job(t, gk, bu, conn, cb_uid, cid, today_cb, job[1], chosen)
                        elif job[0] == "tts":
                            run_tts_job(t, gk, bu, conn, cb_uid, cid, today_cb, job[1], chosen, job[2], job[3])
                continue

            msg = upd.get("message")
            if not msg:
                continue
            cid = msg["chat"]["id"]
            u = msg.get("from", {})
            uid, uname, fname, today = u.get("id", cid), u.get("username", ""), u.get("first_name", ""), date.today().isoformat()
            row = conn.execute("SELECT free_date, free_used, paid_credits, pro_until, referrals, lang FROM users WHERE user_id = ?", (uid,)).fetchone()
            if row is None:
                t0, ref_by, bonus = (msg.get("text") or "").strip(), None, 0
                if t0.startswith("/start ref_") and t0[11:].isdigit():
                    ref_by = int(t0[11:])
                    if ref_by != uid and conn.execute("SELECT 1 FROM users WHERE user_id = ?", (ref_by,)).fetchone():
                        bonus = REFERRAL_BONUS
                        conn.execute("UPDATE users SET paid_credits = paid_credits + ?, referrals = referrals + 1 WHERE user_id = ?", (REFERRAL_BONUS, ref_by))
                conn.execute(
                    "INSERT INTO users (user_id, username, first_name, free_date, free_used, paid_credits, referred_by, lang, created_at) VALUES (?, ?, ?, ?, 0, ?, ?, '', ?)",
                    (uid, uname, fname, today, bonus, ref_by, datetime.now().isoformat(timespec="seconds")),
                )
                conn.commit()
                row = (today, 0, bonus, None, 0, "")
            elif row[0] != today:
                conn.execute("UPDATE users SET free_date = ?, free_used = 0, username = ?, first_name = ? WHERE user_id = ?", (today, uname, fname, uid))
                conn.commit()
                row = (today, 0, row[2], row[3], row[4], row[5])
            else:
                conn.execute("UPDATE users SET username = ?, first_name = ? WHERE user_id = ?", (uname, fname, uid))
                conn.commit()
            fu, pc, pu, refs, ulang = row[1], row[2], row[3], row[4], (row[5] or "")
            if ulang not in ("uz", "ru", "en"):
                ulang = ""
            pro = bool(pu and datetime.fromisoformat(pu) > datetime.now())

            if msg.get("successful_payment"):
                sp = msg["successful_payment"]
                pid, stars = sp.get("invoice_payload", "pack_100"), int(sp.get("total_amount", 0))
                p = PACKS.get(pid, PACKS["pack_100"])
                if p["credits"]:
                    conn.execute("UPDATE users SET paid_credits = paid_credits + ?, stars_spent = stars_spent + ? WHERE user_id = ?", (p["credits"], stars, uid))
                if p["pro_days"]:
                    conn.execute("UPDATE users SET pro_until = ?, stars_spent = stars_spent + ? WHERE user_id = ?", ((datetime.now() + timedelta(days=p["pro_days"])).isoformat(timespec="seconds"), stars, uid))
                conn.commit()
                send_msg(t, cid, f"Payment received! Activated *{p['title']}*.")
                if oid:
                    send_msg(t, oid, f"CHA-CHING! +{stars} Stars ({p['title']}) from @{uname or uid}!")
                continue

            txt = (msg.get("text") or "").strip()
            if txt.startswith("/start"):
                send_msg(
                    t, cid,
                    f"*Welcome to @{bu}!*\n\n"
                    f"I convert *Voice to Text* and *Text to Voice* in *O'zbek*, *Русский*, and *English*.\n\n"
                    f"*How to use:*\n"
                    f"1. *Voice -> Text:* Just send or forward any voice message, audio, or video note.\n"
                    f"2. *Text -> Voice:* Send `/tts your text` (female voice) or `/tts_m your text` (male voice).\n"
                    f"   _(Typos & punctuation are fixed automatically. Use `/tts_raw` for exact text.)_\n\n"
                    f"*Commands:* `/lang` switch language | `/balance` credits (`{FREE_DAILY_LIMIT}/day` free) | `/invite` | `/buy`\n\n"
                    f"*First, which language do you want to use?*",
                    lang_kb(),
                )
                continue
            if txt.startswith("/lang"):
                cur_label = LANG_LABELS.get(ulang, "Not selected")
                send_msg(t, cid, f"Current language: *{cur_label}*\nChoose your language:", lang_kb())
                continue
            if txt.startswith("/buy"):
                send_msg(t, cid, "*Upgrade with Telegram Stars:*", buy_kb())
                continue
            if txt.startswith("/invite"):
                send_msg(t, cid, f"Share your link (+{REFERRAL_BONUS} credits each):\n`https://t.me/{bu}?start=ref_{uid}`")
                continue
            if txt.startswith("/balance"):
                send_msg(t, cid, f"Free today: `{max(0, FREE_DAILY_LIMIT - fu)}/{FREE_DAILY_LIMIT}`\nPaid: `{pc}`\nPro: `{'Active' if pro else 'No'}`", buy_kb())
                continue
            if txt.startswith("/admin") and uid == oid:
                lim = 50 if "all" in txt.lower() else 25
                send_msg(t, cid, format_admin_report(conn, today, limit=lim))
                continue
            if txt.startswith("/tts"):
                cmd = txt.split(None, 1)[0].lower()
                is_male = cmd.startswith("/tts_m")
                is_raw = cmd.startswith("/tts_raw")
                body = txt.split(None, 1)[1].strip() if " " in txt else ""
                if not body:
                    send_msg(t, cid, "Usage: `/tts Assalomu alaykum!` (`/tts_m` male, `/tts_raw` exact text)")
                    continue
                if not ulang:
                    pending_jobs[uid] = ("tts", body, is_male, is_raw)
                    send_msg(t, cid, "Which language is this text in? Choose below:", lang_kb())
                    continue
                run_tts_job(t, gk, bu, conn, uid, cid, today, body, ulang, is_male, is_raw)
                continue

            media = msg.get("voice") or msg.get("audio") or msg.get("video_note")
            if media:
                if not ulang:
                    pending_jobs[uid] = ("stt", media["file_id"])
                    send_msg(t, cid, "Which language is this audio in? Choose below:", lang_kb())
                    continue
                run_stt_job(t, gk, bu, conn, uid, cid, today, media["file_id"], ulang)


web_app = FastAPI(title="UzScribeBot 24/7 Cloud")


@web_app.get("/", response_class=HTMLResponse)
def health():
    return "<h1>@UzScribeBot is Live 24/7 on Render</h1><p><a href='https://t.me/UzScribeBot'>Open @UzScribeBot</a></p>"


@web_app.get("/health")
def health_json():
    return JSONResponse({"ok": True, "service": "UzScribeBot"})


if __name__ == "__main__":
    threading.Thread(target=bot_loop, daemon=True).start()
    uvicorn.run(web_app, host="0.0.0.0", port=int(os.environ.get("PORT", "10000")))
