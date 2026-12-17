"""
@UzScribeBot — 24/7 Cloud Bot (Heroku / Render)
Features:
  - Speech-to-Text (STT): Groq Whisper Large v3 (UZ / RU / EN) + 120B Uzbek Latin cleanup
  - Text-to-Speech (TTS): plain text / /tts / /tts_m neural voices (UZ / RU / EN) + AI typo/comma fixer
  - PDF to Audiobook: layout-aware PyMuPDF extraction + chaptered Edge TTS MP3 audiobook delivery
  - Native Telegram Stars (XTR) billing + /invite + /admin dashboard + Neon PostgreSQL persistence
"""

import asyncio
import csv
import html
import io
import os
import re
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import edge_tts
import requests
import uvicorn
from fastapi import FastAPI
from fastapi.responses import HTMLResponse, JSONResponse

try:
    import psycopg2
except ImportError:
    psycopg2 = None

try:
    from pdf_audiobook import (
        VIBE_PRESETS,
        BookVibe,
        ExtractedBook,
        _sanitize_filename,
        build_chapter_narration_text,
        extract_pdf_book,
        generate_book_vibe,
        synthesize_chapter_mp3,
    )
except ImportError:
    VIBE_PRESETS = {}  # type: ignore[assignment]
    BookVibe = None  # type: ignore[assignment]
    ExtractedBook = None  # type: ignore[assignment]
    _sanitize_filename = None  # type: ignore[assignment]
    build_chapter_narration_text = None  # type: ignore[assignment]
    extract_pdf_book = None  # type: ignore[assignment]
    generate_book_vibe = None  # type: ignore[assignment]
    synthesize_chapter_mp3 = None  # type: ignore[assignment]

DB_PATH = Path(__file__).resolve().parent / "scribe_users.db"
FREE_DAILY_LIMIT, REFERRAL_BONUS = 10, 10
UZ_TZ = timezone(timedelta(hours=5))
BOT_STARTED_AT = time.time()


def now_uz() -> datetime:
    return datetime.now(UZ_TZ).replace(tzinfo=None)


def today_uz() -> str:
    return now_uz().date().isoformat()

LANG_LABELS = {
    "uz": "🇺🇿 O'zbek (UZ)",
    "ru": "🇷🇺 Русский (RU)",
    "en": "🇬🇧 English (EN)",
}

LANG_READY_MSG = {
    "uz": (
        "✅ <b>Til tanlandi: O'zbek (UZ)</b>\n\n"
        "<b>Qanday ishlatish kerak? (3 ta oddiy usul):</b>\n\n"
        "1️⃣ <b>🎙 Ovozni matnga aylantirish:</b>\n"
        "Menga istalgan ovozli xabar, audio yoki yumaloq video yuboring — 1 soniyada toza matn olasiz!\n\n"
        "2️⃣ <b>🔊 Matnni ovozga aylantirish:</b>\n"
        "• Ayol ovozi: shunchaki matn yozing (yoki <code>/tts matn</code>)\n"
        "• Erkak ovozi: <code>/tts_m Assalomu alaykum!</code>\n"
        "<i>(Imlo xatolari va vergullar avtomatik to'g'rilanadi.)</i>\n\n"
        "3️⃣ <b>📚 PDF → Audiokitob:</b>\n"
        "Istalgan <b>.pdf</b> kitob yoki hujjatni yuboring — boblarga bo'lingan tayyor MP3 audiokitob olasiz!\n\n"
        "🎁 Har kuni <b>10 ta bepul</b> foydalanish • Tilni almashtirish: /lang"
    ),
    "ru": (
        "✅ <b>Язык выбран: Русский (RU)</b>\n\n"
        "<b>Как пользоваться? (3 простых способа):</b>\n\n"
        "1️⃣ <b>🎙 Голос в текст:</b>\n"
        "Отправьте или перешлите любое голосовое, аудио или видеокружок — получите чистый текст за 1 секунду!\n\n"
        "2️⃣ <b>🔊 Текст в голос:</b>\n"
        "• Женский голос: просто напишите текст (или <code>/tts текст</code>)\n"
        "• Мужской голос: <code>/tts_m Привет!</code>\n"
        "<i>(Опечатки и запятые исправляются автоматически.)</i>\n\n"
        "3️⃣ <b>📚 PDF → Аудиокнига:</b>\n"
        "Отправьте любой <b>.pdf</b> файл или книгу — бот превратит его в главы MP3 аудиокниги!\n\n"
        "🎁 <b>10 бесплатных</b> использований каждый день • Сменить язык: /lang"
    ),
    "en": (
        "✅ <b>Language set: English (EN)</b>\n\n"
        "<b>How to use (3 simple ways):</b>\n\n"
        "1️⃣ <b>🎙 Voice → Text:</b>\n"
        "Send or forward any voice message, audio, or video circle — get clean text in 1 second!\n\n"
        "2️⃣ <b>🔊 Text → Voice:</b>\n"
        "• Female voice: just send any text (or <code>/tts text</code>)\n"
        "• Male voice: <code>/tts_m Hello there!</code>\n"
        "<i>(Typos and commas are fixed automatically.)</i>\n\n"
        "3️⃣ <b>📚 PDF → Audiobook:</b>\n"
        "Send any <b>.pdf</b> book or document — get a clean chaptered MP3 audiobook right in Telegram!\n\n"
        "🎁 <b>10 free</b> uses every day • Switch language: /lang"
    ),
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


class DBConn:
    """Unified SQLite / PostgreSQL (Neon) connection with auto-reconnect."""

    def __init__(self, db_url: str = ""):
        self.db_url = db_url.strip()
        if self.db_url.startswith("postgres://"):
            self.db_url = "postgresql://" + self.db_url[len("postgres://"):]
        self.is_pg = bool(self.db_url and psycopg2 is not None)
        self._conn = None
        self._connect()

    def _connect(self):
        if self.is_pg:
            self._conn = psycopg2.connect(self.db_url, connect_timeout=15)
            self._conn.autocommit = True
        else:
            self._conn = sqlite3.connect(str(DB_PATH), check_same_thread=False)

    def execute(self, sql: str, params: tuple = ()):
        if not self.is_pg:
            return self._conn.execute(sql, params)
        pg_sql = sql.replace("?", "%s")
        for attempt in range(2):
            try:
                if self._conn is None or self._conn.closed:
                    self._connect()
                cur = self._conn.cursor()
                cur.execute(pg_sql, params)
                return cur
            except (psycopg2.OperationalError, psycopg2.InterfaceError):
                if attempt == 1:
                    raise
                try:
                    self._conn.close()
                except Exception:
                    pass
                self._connect()

    def commit(self):
        if not self.is_pg and self._conn is not None:
            self._conn.commit()


def init_db() -> DBConn:
    db_url = os.environ.get("DATABASE_URL", "").strip()
    c = DBConn(db_url)
    c.execute(
        """
        CREATE TABLE IF NOT EXISTS users (
            user_id BIGINT PRIMARY KEY, username TEXT, first_name TEXT,
            free_date TEXT, free_used INTEGER DEFAULT 0, paid_credits INTEGER DEFAULT 0,
            pro_until TEXT, referred_by BIGINT, referrals INTEGER DEFAULT 0,
            total_uses INTEGER DEFAULT 0, stars_spent INTEGER DEFAULT 0,
            lang TEXT DEFAULT '', created_at TEXT,
            last_active TEXT, stt_uses INTEGER DEFAULT 0, tts_uses INTEGER DEFAULT 0,
            pdf_uses INTEGER DEFAULT 0
        )
        """
    )
    for col_def in ("last_active TEXT", "stt_uses INTEGER DEFAULT 0", "tts_uses INTEGER DEFAULT 0", "pdf_uses INTEGER DEFAULT 0"):
        try:
            c.execute(f"ALTER TABLE users ADD COLUMN {col_def}")
        except Exception:
            pass
    c.commit()
    print(f"[render] DB initialized: {'PostgreSQL (Neon)' if c.is_pg else 'SQLite (local)'}", flush=True)
    return c


def send_msg(t: str, cid: int, txt: str, rm: dict | None = None, parse_mode: str = "Markdown") -> bool:
    p = {"chat_id": cid, "text": txt[:4000], "parse_mode": parse_mode}
    if rm:
        p["reply_markup"] = rm
    r = SESSION.post(api(t, "sendMessage"), json=p, timeout=20).json()
    if not r.get("ok"):
        p.pop("parse_mode", None)
        r = SESSION.post(api(t, "sendMessage"), json=p, timeout=20).json()
    return bool(r.get("ok"))


def send_msg_id(t: str, cid: int, txt: str, rm: dict | None = None, parse_mode: str = "HTML") -> int | None:
    p = {"chat_id": cid, "text": txt[:4000], "parse_mode": parse_mode}
    if rm:
        p["reply_markup"] = rm
    r = SESSION.post(api(t, "sendMessage"), json=p, timeout=20).json()
    if not r.get("ok"):
        p.pop("parse_mode", None)
        r = SESSION.post(api(t, "sendMessage"), json=p, timeout=20).json()
    return r.get("result", {}).get("message_id") if r.get("ok") else None


def edit_msg(t: str, cid: int, mid: int, txt: str, rm: dict | None = None, parse_mode: str = "HTML"):
    p = {"chat_id": cid, "message_id": mid, "text": txt[:4000], "parse_mode": parse_mode}
    if rm:
        p["reply_markup"] = rm
    SESSION.post(api(t, "editMessageText"), json=p, timeout=20)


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
            [{"text": "🇺🇿 O'zbek (UZ)", "callback_data": "lang:uz"}, {"text": "🇷🇺 Русский (RU)", "callback_data": "lang:ru"}],
            [{"text": "🇬🇧 English (EN)", "callback_data": "lang:en"}],
        ]
    }


def tts_lang_kb() -> dict:
    return {
        "inline_keyboard": [
            [{"text": "🇺🇿 O'zbek (UZ)", "callback_data": "ttslang:uz"}, {"text": "🇷🇺 Русский (RU)", "callback_data": "ttslang:ru"}],
            [{"text": "🇬🇧 English (EN)", "callback_data": "ttslang:en"}],
        ]
    }


def consume_credit(conn: sqlite3.Connection, uid: int, today: str, kind: str = "stt") -> str | None:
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
    now_dt = now_uz()
    now_iso = now_dt.isoformat(timespec="seconds")
    pro = bool(pu and datetime.fromisoformat(pu) > now_dt)
    kind_col = {"tts": "tts_uses", "pdf": "pdf_uses"}.get(kind, "stt_uses")
    if pro:
        conn.execute(
            f"UPDATE users SET total_uses = total_uses + 1, {kind_col} = COALESCE({kind_col}, 0) + 1, last_active = ? WHERE user_id = ?",
            (now_iso, uid),
        )
        tier = "pro"
    elif fu < FREE_DAILY_LIMIT:
        conn.execute(
            f"UPDATE users SET free_used = free_used + 1, total_uses = total_uses + 1, {kind_col} = COALESCE({kind_col}, 0) + 1, last_active = ? WHERE user_id = ?",
            (now_iso, uid),
        )
        tier = "free"
    elif pc > 0:
        conn.execute(
            f"UPDATE users SET paid_credits = paid_credits - 1, total_uses = total_uses + 1, {kind_col} = COALESCE({kind_col}, 0) + 1, last_active = ? WHERE user_id = ?",
            (now_iso, uid),
        )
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


def _whisper_call(gk: str, audio_bytes: bytes, safe_name: str, mime: str, lang: str = "") -> tuple[str, str]:
    h = {"Authorization": f"Bearer {gk}"}
    d = {"model": "whisper-large-v3", "response_format": "verbose_json"}
    if lang in ("uz", "ru", "en"):
        d["language"] = lang
    if lang == "uz":
        d["prompt"] = (
            "Assalomu alaykum! O'zbekiston, Toshkent, ovozli xabar, uchrashuv, loyiha, "
            "rahmat, yaxshimisiz, vaqt, soniya, matn, tarjima, o', g', sh, ch."
        )
    elif not lang:
        d["prompt"] = "Assalomu alaykum! Привет! Hello! O'zbekiston, Toshkent, o', g', sh, ch."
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
    j = r.json()
    return (j.get("text") or "").strip(), (j.get("language") or "").strip().lower()


def groq_transcribe(gk: str, audio_bytes: bytes, fname: str, lang: str = "uz") -> str:
    safe_name, mime = normalize_audio_name(fname)
    lang_map = {"uz": "uz", "uzbek": "uz", "ru": "ru", "russian": "ru", "en": "en", "english": "en"}
    slavic_fallback = {"ukrainian", "belarusian", "bulgarian", "serbian", "macedonian"}

    forced = lang if lang in ("uz", "ru", "en") else ""
    raw, detected = _whisper_call(gk, audio_bytes, safe_name, mime, lang=forced)
    final_lang = forced or lang_map.get(detected, "")

    if not final_lang and raw:
        fallback_lang = "ru" if detected in slavic_fallback else "uz"
        print(f"[render] stt detected unsupported lang '{detected}', retrying as '{fallback_lang}'", flush=True)
        raw, _ = _whisper_call(gk, audio_bytes, safe_name, mime, lang=fallback_lang)
        final_lang = fallback_lang

    if final_lang == "uz" and len(raw) >= 4:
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


def detect_tts_lang(gk: str, text: str) -> str:
    raw = text.strip()[:400]
    if not raw or not any(ch.isalpha() for ch in raw):
        return ""
    prompt = (
        "You are a strict language detector for text-to-speech. "
        "Identify the language of the text inside <text> tags out of ONLY these 3 languages: "
        "uz (Uzbek), ru (Russian), en (English). "
        "If the text is clearly Uzbek, output: uz\n"
        "If the text is clearly Russian, output: ru\n"
        "If the text is clearly English, output: en\n"
        "If it is ambiguous, mixed between languages, too short to be sure, or any other language, output: unknown\n"
        "Output ONLY one lowercase word: uz, ru, en, or unknown."
    )
    try:
        res = groq_llm(gk, prompt, raw, model="openai/gpt-oss-20b", tag="text", temperature=0.0).strip().lower()
        tok = res.split()[0].strip(".,:;\"'`") if res else ""
        if tok in ("uz", "ru", "en"):
            return tok
    except Exception as e:
        print(f"[render] tts lang detect err: {e}", flush=True)
    return ""


def refine_tts_text(gk: str, text: str, lang: str = "uz") -> str:
    raw = text.strip()[:1200]
    if len(raw) < 3:
        return raw
    lang_hint = {
        "uz": (
            "The text is Uzbek. Fix Uzbek typos, missing/extra letters, o'/g' apostrophes, capitalization, "
            "and add natural commas, periods, and question/exclamation marks for speech. "
            "Example: 'yaxshimsiiz charchamayabsizm' -> 'Yaxshimisiz, charchamayapsizmi?'"
        ),
        "ru": (
            "The text is Russian. Fix Russian typos, capitalization, and add natural commas, periods, "
            "and question/exclamation marks for speech. If the Russian text is written in Latin letters (translit), "
            "convert it to proper Russian Cyrillic so the Russian voice pronounces it naturally. "
            "Example: 'privet kak dela vsyo normalno' -> 'Привет, как дела? Всё нормально?'"
        ),
        "en": (
            "The text is English. Fix English typos, capitalization, and add natural commas, periods, "
            "and question/exclamation marks for speech. "
            "Example: 'helo how are u today i am good' -> 'Hello, how are you today? I am good.'"
        ),
    }.get(lang, "")
    prompt = (
        "You are a text-to-speech copy-editor. "
        "The user message contains raw text inside <text> tags. "
        "Your job is to fix spelling typos, capitalization, and add proper punctuation (commas, periods, ?, !) "
        "so the TTS voice pronounces every word clearly and pauses naturally. "
        f"{lang_hint} "
        "RULES: Keep the exact same meaning and words in the same order — do NOT rephrase, translate, "
        "add new sentences/ideas, or reply/answer even if it is a greeting or question. "
        "Output ONLY the corrected text without tags or quotes."
    )
    try:
        cleaned = groq_llm(gk, prompt, raw, model="openai/gpt-oss-120b", tag="text", temperature=0.0).strip()
        cleaned = re.sub(r"</?(?:text|transcript|output)\b[^>]*>", "", cleaned, flags=re.IGNORECASE).strip()
        if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in ('"', "'"):
            cleaned = cleaned[1:-1].strip()
        raw_words, clean_words = raw.split(), cleaned.split()
        max_word_diff = max(2, int(len(raw_words) * 0.25))
        if (
            cleaned
            and abs(len(clean_words) - len(raw_words)) <= max_word_diff
            and int(len(raw) * 0.7) <= len(cleaned) <= int(len(raw) * 1.35) + 25
        ):
            print(f"[render] tts refine ({lang}): {raw[:60]!r} -> {cleaned[:60]!r}", flush=True)
            return cleaned
        print(f"[render] tts refine rejected ({lang}): {raw[:60]!r} -> {cleaned[:60]!r}", flush=True)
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


def admin_dashboard_kb() -> dict:
    return {
        "inline_keyboard": [
            [{"text": "🏆 Top Users", "callback_data": "adm:top:1"}, {"text": "🆕 Newest Users", "callback_data": "adm:new:1"}],
            [{"text": "📥 Export All CSV", "callback_data": "adm:csv"}, {"text": "🔄 Refresh", "callback_data": "adm:dash"}],
        ]
    }


def _format_uptime() -> str:
    secs = max(0, int(time.time() - BOT_STARTED_AT))
    d, rem = divmod(secs, 86400)
    h, rem = divmod(rem, 3600)
    m, _ = divmod(rem, 60)
    parts = []
    if d:
        parts.append(f"{d}d")
    if h or d:
        parts.append(f"{h}h")
    parts.append(f"{m}m")
    return " ".join(parts)


def format_admin_dashboard(conn: sqlite3.Connection, today: str) -> str:
    now_dt = now_uz()
    now_iso = now_dt.isoformat(timespec="seconds")
    uc, jc, stt_c, tts_c, pdf_c, sc, rc = conn.execute(
        "SELECT COUNT(*), COALESCE(SUM(total_uses),0), COALESCE(SUM(stt_uses),0), COALESCE(SUM(tts_uses),0), COALESCE(SUM(pdf_uses),0), COALESCE(SUM(stars_spent),0), COALESCE(SUM(referrals),0) FROM users"
    ).fetchone()
    active_today = conn.execute(
        "SELECT COUNT(*) FROM users WHERE substr(COALESCE(last_active, ''), 1, 10) = ? OR (free_date = ? AND free_used > 0)",
        (today, today),
    ).fetchone()[0]
    new_today = conn.execute(
        "SELECT COUNT(*) FROM users WHERE substr(COALESCE(created_at, ''), 1, 10) = ?",
        (today,),
    ).fetchone()[0]
    pro_cnt = conn.execute(
        "SELECT COUNT(*) FROM users WHERE pro_until IS NOT NULL AND pro_until > ?",
        (now_iso,),
    ).fetchone()[0]
    lang_rows = conn.execute(
        "SELECT COALESCE(NULLIF(lang, ''), 'unset'), COUNT(*) FROM users GROUP BY COALESCE(NULLIF(lang, ''), 'unset')"
    ).fetchall()
    lmap = dict(lang_rows)

    db_label = "PostgreSQL (Persistent)" if getattr(conn, "is_pg", False) else "SQLite (Local)"

    return (
        f"🛠 <b>Admin Dashboard</b>\n"
        f"🕒 <code>{now_dt.strftime('%Y-%m-%d %H:%M')} (UZT)</code> | ⏱ Uptime: <code>{_format_uptime()}</code>\n"
        f"🗄 <b>DB:</b> <code>{db_label}</code>\n\n"
        f"👥 <b>Users:</b> <code>{uc}</code>\n"
        f"• Active today: <code>{active_today}</code> | New today: <code>{new_today}</code>\n"
        f"• Active Pro: <code>{pro_cnt}</code>\n\n"
        f"📊 <b>Usage &amp; Revenue:</b>\n"
        f"• Total jobs: <code>{jc}</code> (🎙 STT: <code>{stt_c}</code> | 🔊 TTS: <code>{tts_c}</code> | 📚 PDF: <code>{pdf_c}</code>)\n"
        f"• Referrals: <code>{rc}</code>\n"
        f"• Stars: <code>{sc}</code> (~<code>${sc * 0.013:.2f}</code>)\n\n"
        f"🌍 <b>Languages:</b> 🇺🇿 <code>{lmap.get('uz', 0)}</code> | 🇷🇺 <code>{lmap.get('ru', 0)}</code> | 🇬🇧 <code>{lmap.get('en', 0)}</code> | ❓ <code>{lmap.get('unset', 0)}</code>\n\n"
        f"⚙️ <b>Admin Commands:</b>\n"
        f"• <code>/admin user &lt;id&gt;</code> — inspect user\n"
        f"• <code>/admin add &lt;id&gt; &lt;credits&gt;</code> — add/remove credits\n"
        f"• <code>/admin pro &lt;id&gt; &lt;days&gt;</code> — grant Pro days\n"
        f"• <code>/admin broadcast &lt;msg&gt;</code> — message all users\n"
        f"• <code>/admin gift &lt;credits&gt; &lt;msg&gt;</code> — broadcast &amp; gift delivered users\n"
        f"• <code>/admin gift_ids &lt;credits&gt; &lt;id1,id2&gt; | &lt;msg&gt;</code> — recover &amp; gift IDs"
    )


def format_admin_users_page(conn: sqlite3.Connection, today: str, sort: str = "top", page: int = 1, per_page: int = 10) -> tuple[str, dict]:
    now_iso = now_uz().isoformat(timespec="seconds")
    total = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    pages = max(1, (total + per_page - 1) // per_page)
    page = max(1, min(page, pages))
    offset = (page - 1) * per_page

    order_sql = (
        "ORDER BY COALESCE(created_at, '') DESC, user_id DESC"
        if sort == "new"
        else "ORDER BY total_uses DESC, COALESCE(created_at, '') DESC, user_id ASC"
    )
    rows = conn.execute(
        f"""
        SELECT user_id, username, first_name, lang, total_uses, COALESCE(stt_uses, 0), COALESCE(tts_uses, 0),
               free_date, free_used, paid_credits, referrals, stars_spent, pro_until, created_at
        FROM users
        {order_sql}
        LIMIT ? OFFSET ?
        """,
        (per_page, offset),
    ).fetchall()

    title = "🆕 Newest Users" if sort == "new" else "🏆 Top Users"
    lines = [f"<b>{title}</b> — Page <code>{page}/{pages}</code> (Total: <code>{total}</code>)\n"]
    if not rows:
        lines.append("<i>No users yet.</i>")
    for idx, r in enumerate(rows, offset + 1):
        uid_, un_, fn_, lg_, tu_, stt_, tts_, fd_, fu_, pc_, rf_, st_, pu_, cr_ = r
        nick = f"@{html.escape(un_)}" if un_ else "<i>no_nick</i>"
        name = html.escape((fn_ or "")[:20])
        pro_tag = " <b>[PRO]</b>" if (pu_ and pu_ > now_iso) else ""
        today_used = fu_ if fd_ == today else 0
        lang_tag = (lg_ or "—").upper()
        joined = (cr_ or "")[:10] or "—"
        lines.append(
            f"<b>{idx}.</b> {nick} ({name}) <code>{uid_}</code>{pro_tag}\n"
            f"   jobs:<code>{tu_}</code> (🎙{stt_}/🔊{tts_}) | today:<code>{today_used}/{FREE_DAILY_LIMIT}</code> | paid:<code>{pc_}</code> | ⭐<code>{st_}</code> | {lang_tag} | {joined}"
        )

    nav_row = []
    if page > 1:
        nav_row.append({"text": "⬅️ Prev", "callback_data": f"adm:{sort}:{page - 1}"})
    nav_row.append({"text": f"📄 {page}/{pages}", "callback_data": f"adm:{sort}:{page}"})
    if page < pages:
        nav_row.append({"text": "Next ➡️", "callback_data": f"adm:{sort}:{page + 1}"})

    other_sort = "new" if sort == "top" else "top"
    other_label = "🆕 Switch to Newest" if sort == "top" else "🏆 Switch to Top"
    kb = {
        "inline_keyboard": [
            nav_row,
            [{"text": other_label, "callback_data": f"adm:{other_sort}:1"}, {"text": "📥 CSV", "callback_data": "adm:csv"}],
            [{"text": "⬅️ Back to Dashboard", "callback_data": "adm:dash"}],
        ]
    }
    return "\n".join(lines), kb


def export_users_csv(conn: sqlite3.Connection) -> bytes:
    rows = conn.execute(
        """
        SELECT user_id, username, first_name, lang, total_uses, COALESCE(stt_uses, 0), COALESCE(tts_uses, 0),
               free_date, free_used, paid_credits, pro_until, referrals, stars_spent, created_at, last_active
        FROM users
        ORDER BY COALESCE(created_at, '') DESC, user_id ASC
        """
    ).fetchall()
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["user_id", "username", "first_name", "lang", "total_uses", "stt_uses", "tts_uses", "free_date", "free_used", "paid_credits", "pro_until", "referrals", "stars_spent", "created_at", "last_active"])
    w.writerows(rows)
    return buf.getvalue().encode("utf-8")


def format_admin_user_detail(conn: sqlite3.Connection, target_uid: int, today: str) -> str:
    r = conn.execute(
        """
        SELECT user_id, username, first_name, lang, total_uses, COALESCE(stt_uses, 0), COALESCE(tts_uses, 0),
               free_date, free_used, paid_credits, pro_until, referred_by, referrals, stars_spent, created_at, last_active
        FROM users WHERE user_id = ?
        """,
        (target_uid,),
    ).fetchone()
    if not r:
        return f"❌ User <code>{target_uid}</code> not found."
    uid_, un_, fn_, lg_, tu_, stt_, tts_, fd_, fu_, pc_, pu_, rb_, rf_, st_, cr_, la_ = r
    now_iso = now_uz().isoformat(timespec="seconds")
    pro_status = f"Active until <code>{pu_[:16]}</code>" if (pu_ and pu_ > now_iso) else "No"
    today_used = fu_ if fd_ == today else 0
    nick = f"@{html.escape(un_)}" if un_ else "<i>none</i>"
    return (
        f"👤 <b>User Profile</b>\n"
        f"• ID: <code>{uid_}</code>\n"
        f"• Username: {nick} | Name: {html.escape(fn_ or '—')}\n"
        f"• Language: <code>{(lg_ or 'unset').upper()}</code>\n"
        f"• Free today: <code>{today_used}/{FREE_DAILY_LIMIT}</code> | Paid credits: <code>{pc_}</code>\n"
        f"• Pro: {pro_status}\n"
        f"• Total jobs: <code>{tu_}</code> (🎙 STT: <code>{stt_}</code> | 🔊 TTS: <code>{tts_}</code>)\n"
        f"• Referrals: <code>{rf_}</code> (referred by: <code>{rb_ or '—'}</code>) | Stars: <code>{st_}</code>\n"
        f"• Joined: <code>{(cr_ or '—')[:19]}</code>\n"
        f"• Last active: <code>{(la_ or '—')[:19]}</code>"
    )


def _fmt_duration(minutes: int) -> str:
    mins = max(1, int(minutes))
    if mins < 60:
        return f"~{mins} min"
    h, m = divmod(mins, 60)
    return f"~{h}h {m}m" if m else f"~{h}h"


def format_pdf_preview(
    book: "ExtractedBook",
    lang: str,
    vibe_id: str = "classic",
    book_vibe: "BookVibe | None" = None,
) -> tuple[str, dict]:
    lang_str = LANG_LABELS.get(lang, "❓ Choose language below")
    vibe = VIBE_PRESETS.get(vibe_id, VIBE_PRESETS.get("classic", {"emoji": "🎧", "name": "Classic Audible", "short_desc": ""}))
    trunc_note = "\n<i>⚠️ Large book — first ~250k chars will be converted.</i>" if book.truncated else ""
    if book.ocr_pages_done > 0:
        scan_note = f"\n<i>🔎 OCR read {book.ocr_pages_done} scanned page(s).</i>"
    elif book.scanned_pages > 0:
        scan_note = f"\n<i>ℹ️ Skipped {book.scanned_pages} image-only page(s).</i>"
    else:
        scan_note = ""
    mood_line = f"✨ <b>Mood:</b> {html.escape(book_vibe.mood_label)}\n" if book_vibe and book_vibe.mood_label else ""
    tag_line = f"<i>“{html.escape(book_vibe.tagline)}”</i>\n\n" if book_vibe and book_vibe.tagline else "\n"
    txt = (
        f"📚 <b>PDF Audiobook Ready</b>\n\n"
        f"📖 <b>Title:</b> {html.escape(book.title)}\n"
        f"✍️ <b>Author:</b> {html.escape(book.author)}\n"
        f"{mood_line}"
        f"📄 <b>Pages:</b> <code>{book.total_pages}</code> | 🎧 <b>Parts:</b> <code>{len(book.chapters)}</code> + <b>Track 00 Intro</b>\n"
        f"📝 <b>Words:</b> <code>{book.total_words:,}</code> ({_fmt_duration(book.est_minutes)})\n"
        f"🌍 <b>Language:</b> {lang_str}\n"
        f"{vibe['emoji']} <b>Vibe:</b> {html.escape(vibe['name'])} — <i>{html.escape(vibe['short_desc'])}</i>\n"
        f"{tag_line}"
        f"{scan_note}{trunc_note}\n"
        f"{'👇 <b>Pick a voice to start generating (or change vibe):</b>' if lang in ('uz', 'ru', 'en') else '👇 <b>First, select the book language:</b>'}"
    )
    rows: list[list[dict]] = []
    if lang in ("uz", "ru", "en"):
        rows.append([
            {"text": "👩 Female Voice", "callback_data": "pdf:go:f"},
            {"text": "👨 Male Voice", "callback_data": "pdf:go:m"},
        ])
    rows.append([
        {"text": ("✅ " if vibe_id == "classic" else "") + "🎧 Classic", "callback_data": "pdf:vibe:classic"},
        {"text": ("✅ " if vibe_id == "storyteller" else "") + "🕯️ Storyteller", "callback_data": "pdf:vibe:storyteller"},
    ])
    rows.append([
        {"text": ("✅ " if vibe_id == "meaning" else "") + "💡 Deep Meaning", "callback_data": "pdf:vibe:meaning"},
        {"text": ("✅ " if vibe_id == "focus" else "") + "⚡ Fast Focus", "callback_data": "pdf:vibe:focus"},
    ])
    rows.append([
        {"text": ("✅ " if lang == "uz" else "") + "🇺🇿 UZ", "callback_data": "pdf:lang:uz"},
        {"text": ("✅ " if lang == "ru" else "") + "🇷🇺 RU", "callback_data": "pdf:lang:ru"},
        {"text": ("✅ " if lang == "en" else "") + "🇬🇧 EN", "callback_data": "pdf:lang:en"},
    ])
    rows.append([{"text": "❌ Cancel", "callback_data": "pdf:cancel"}])
    return txt, {"inline_keyboard": rows}


def run_pdf_audiobook_worker(
    t: str,
    gk: str,
    bu: str,
    uid: int,
    cid: int,
    status_mid: int | None,
    book: "ExtractedBook",
    lang: str,
    is_male: bool,
    vibe_id: str,
    book_vibe: "BookVibe | None",
    active_set: set[int],
):
    ws = requests.Session()
    voice_pair = TTS_VOICES.get(lang, TTS_VOICES["en"])
    voice = voice_pair[1] if is_male else voice_pair[0]
    voice_label = "Male" if is_male else "Female"
    vibe = VIBE_PRESETS.get(vibe_id, VIBE_PRESETS.get("classic", {"emoji": "🎧", "name": "Classic Audible", "rate": "+0%", "pitch": "+0Hz", "include_opening_track": True, "include_chapter_notes": False}))
    rate = vibe.get("rate", "+0%")
    pitch = vibe.get("pitch", "+0Hz")
    include_notes = bool(vibe.get("include_chapter_notes", False))
    total_parts = len(book.chapters)
    sent_parts = 0
    intro_sent = False

    def _worker_llm(sys_p: str, usr_p: str) -> str:
        for m in ("openai/gpt-oss-120b", "openai/gpt-oss-20b"):
            r = ws.post(
                "https://api.groq.com/openai/v1/chat/completions",
                headers={"Authorization": f"Bearer {gk}", "Content-Type": "application/json"},
                json={
                    "model": m,
                    "reasoning_effort": "low",
                    "temperature": 0.3,
                    "max_completion_tokens": 512,
                    "messages": [
                        {"role": "system", "content": sys_p},
                        {"role": "user", "content": f"<text>\n{usr_p[:4000]}\n</text>"},
                    ],
                },
                timeout=25,
            )
            if r.ok:
                out = (r.json()["choices"][0]["message"].get("content") or "").strip()
                if out:
                    return out
        return ""

    def _edit_status(msg_html: str):
        if status_mid:
            try:
                ws.post(
                    api(t, "editMessageText"),
                    json={"chat_id": cid, "message_id": status_mid, "text": msg_html[:4000], "parse_mode": "HTML"},
                    timeout=15,
                )
            except Exception:
                pass

    try:
        # Track 00: Separate Opening Meaning Hook audio right before Chapter 1
        if vibe.get("include_opening_track", True):
            bv = book_vibe or generate_book_vibe(book, lang, _worker_llm)
            if bv and bv.opening_intro:
                _edit_status(
                    f"🎬 <b>Generating Track 00: Opening Meaning Intro...</b>\n"
                    f"📖 {html.escape(book.title)}\n"
                    f"{vibe['emoji']} Vibe: <b>{html.escape(vibe['name'])}</b> | 🎙 {LANG_LABELS.get(lang, lang.upper())} ({voice_label})"
                )
                try:
                    ws.post(api(t, "sendChatAction"), json={"chat_id": cid, "action": "upload_voice"}, timeout=10)
                except Exception:
                    pass
                intro_mp3 = synthesize_chapter_mp3(bv.opening_intro, voice, rate=rate, pitch=pitch, concurrency=2)
                if intro_mp3:
                    resp0 = ws.post(
                        api(t, "sendAudio"),
                        data={
                            "chat_id": cid,
                            "title": f"00 — Opening Intro ({book.title[:36]})",
                            "performer": book.author[:64],
                            "caption": f"🎬 Track 00 — Opening Meaning Intro\n📖 {book.title}\n{vibe['emoji']} {vibe['name']} • @{bu}"[:1000],
                        },
                        files={"audio": ("00_Opening_Intro.mp3", intro_mp3, "audio/mpeg")},
                        timeout=60,
                    ).json()
                    if resp0.get("ok"):
                        intro_sent = True

        for idx, ch in enumerate(book.chapters, 1):
            _edit_status(
                f"🎧 <b>Generating Audiobook...</b>\n"
                f"📖 {html.escape(book.title)}\n"
                f"🔊 Part <code>{idx}/{total_parts}</code>: <i>{html.escape(ch.title[:60])}</i>\n"
                f"{vibe['emoji']} Vibe: <b>{html.escape(vibe['name'])}</b> | 🎙 {LANG_LABELS.get(lang, lang.upper())} ({voice_label})"
            )
            try:
                ws.post(api(t, "sendChatAction"), json={"chat_id": cid, "action": "upload_voice"}, timeout=10)
            except Exception:
                pass

            narration_text = build_chapter_narration_text(ch, lang, include_notes, _worker_llm) if include_notes else ch.text
            mp3_bytes = synthesize_chapter_mp3(narration_text, voice, rate=rate, pitch=pitch, concurrency=4)
            if not mp3_bytes:
                continue

            safe_base = _sanitize_filename(f"{idx:02d}_{ch.title}", max_len=50)
            audio_title = f"{idx}/{total_parts} — {ch.title}"[:64] if total_parts > 1 else book.title[:64]
            caption = (
                f"🎧 {book.title}\n"
                f"Part {idx}/{total_parts}: {ch.title} (pp. {ch.start_page}-{ch.end_page})\n"
                f"{vibe['emoji']} {vibe['name']} • @{bu}"
            )[:1000]
            resp = ws.post(
                api(t, "sendAudio"),
                data={
                    "chat_id": cid,
                    "title": audio_title,
                    "performer": book.author[:64],
                    "caption": caption,
                },
                files={"audio": (f"{safe_base}.mp3", mp3_bytes, "audio/mpeg")},
                timeout=120,
            ).json()
            if resp.get("ok"):
                sent_parts += 1
            else:
                print(f"[render] pdf sendAudio err part {idx}: {str(resp)[:200]}", flush=True)

        if sent_parts > 0:
            intro_note = " + Track 00 Intro" if intro_sent else ""
            _edit_status(
                f"✅ <b>Audiobook Complete!</b>\n"
                f"📖 {html.escape(book.title)}\n"
                f"{vibe['emoji']} Vibe: <b>{html.escape(vibe['name'])}</b>\n"
                f"🎧 Sent <code>{sent_parts}/{total_parts}</code> part(s){intro_note} ({_fmt_duration(book.est_minutes)})."
            )
        else:
            _edit_status("❌ Could not generate audio from this PDF. Please try again.")
    except Exception as e:
        print(f"[render] pdf worker err: {e}", flush=True)
        _edit_status("❌ Audiobook generation failed — please try again.")
    finally:
        active_set.discard(uid)
        try:
            ws.close()
        except Exception:
            pass


def run_tts_job(t: str, gk: str, bu: str, conn: sqlite3.Connection, uid: int, cid: int, today: str, body: str, lang: str, is_male: bool, is_raw: bool):
    tier = consume_credit(conn, uid, today, kind="tts")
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
    tier = consume_credit(conn, uid, today, kind="stt")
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
    ocr_key = os.environ.get("OCR_SPACE_API_KEY", "").strip()
    oid = int(os.environ.get("OWNER_CHAT_ID", "0") or "0")
    if not t or not gk:
        print("[render] Missing SCRIBE_BOT_TOKEN or GROQ_API_KEY", flush=True)
        return
    conn = init_db()
    bu = SESSION.get(api(t, "getMe"), timeout=15).json()["result"]["username"]
    print(f"[render] @{bu} 24/7 cloud bot live (STT + TTS + PDF Audiobook | UZ / RU / EN)!", flush=True)
    offset = 0
    pending_jobs: dict[int, tuple] = {}
    pending_pdfs: dict[int, dict] = {}
    active_pdf_users: set[int] = set()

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
                    send_msg(t, cid, LANG_READY_MSG[chosen], parse_mode="HTML")
                    if job:
                        today_cb = today_uz()
                        if job[0] == "stt":
                            run_stt_job(t, gk, bu, conn, cb_uid, cid, today_cb, job[1], chosen)
                        elif job[0] == "tts":
                            run_tts_job(t, gk, bu, conn, cb_uid, cid, today_cb, job[1], chosen, job[2], job[3])
                elif data.startswith("ttslang:") and data[8:] in ("uz", "ru", "en"):
                    chosen = data[8:]
                    SESSION.post(api(t, "answerCallbackQuery"), json={"callback_query_id": cb["id"], "text": f"Generating {chosen.upper()} voice..."}, timeout=10)
                    job = pending_jobs.pop(cb_uid, None)
                    if job and job[0] == "tts":
                        run_tts_job(t, gk, bu, conn, cb_uid, cid, today_uz(), job[1], chosen, job[2], job[3])
                    else:
                        send_msg(t, cid, "That TTS request expired — please send `/tts your text` again.")
                elif data.startswith("pdf:"):
                    mid = cb["message"]["message_id"]
                    if data == "pdf:cancel":
                        pending_pdfs.pop(cb_uid, None)
                        SESSION.post(api(t, "answerCallbackQuery"), json={"callback_query_id": cb["id"], "text": "Cancelled"}, timeout=10)
                        edit_msg(t, cid, mid, "❌ PDF audiobook cancelled.", parse_mode="HTML")
                    elif data.startswith("pdf:lang:") and data[9:] in ("uz", "ru", "en"):
                        chosen = data[9:]
                        item = pending_pdfs.get(cb_uid)
                        SESSION.post(api(t, "answerCallbackQuery"), json={"callback_query_id": cb["id"], "text": f"Language: {chosen.upper()}"}, timeout=10)
                        if not item:
                            edit_msg(t, cid, mid, "⏳ This PDF session expired — please send the PDF again.", parse_mode="HTML")
                        else:
                            item["lang"] = chosen
                            bv = generate_book_vibe(
                                item["book"],
                                chosen,
                                lambda sp, up: groq_llm(gk, sp, up, model="openai/gpt-oss-120b", tag="text", temperature=0.3),
                            )
                            item["book_vibe"] = bv
                            ptxt, pkb = format_pdf_preview(item["book"], chosen, item.get("vibe", "classic"), bv)
                            edit_msg(t, cid, mid, ptxt, pkb, parse_mode="HTML")
                    elif data.startswith("pdf:vibe:") and data[9:] in VIBE_PRESETS:
                        chosen_vibe = data[9:]
                        item = pending_pdfs.get(cb_uid)
                        vmeta = VIBE_PRESETS[chosen_vibe]
                        SESSION.post(api(t, "answerCallbackQuery"), json={"callback_query_id": cb["id"], "text": f"{vmeta['emoji']} {vmeta['name']}"}, timeout=10)
                        if not item:
                            edit_msg(t, cid, mid, "⏳ This PDF session expired — please send the PDF again.", parse_mode="HTML")
                        else:
                            item["vibe"] = chosen_vibe
                            ptxt, pkb = format_pdf_preview(item["book"], item.get("lang", ""), chosen_vibe, item.get("book_vibe"))
                            edit_msg(t, cid, mid, ptxt, pkb, parse_mode="HTML")
                    elif data in ("pdf:go:f", "pdf:go:m"):
                        item = pending_pdfs.get(cb_uid)
                        if not item:
                            SESSION.post(api(t, "answerCallbackQuery"), json={"callback_query_id": cb["id"], "text": "Expired"}, timeout=10)
                            edit_msg(t, cid, mid, "⏳ This PDF session expired — please send the PDF again.", parse_mode="HTML")
                        elif cb_uid in active_pdf_users:
                            SESSION.post(api(t, "answerCallbackQuery"), json={"callback_query_id": cb["id"], "text": "Already generating a book..."}, timeout=10)
                        else:
                            chosen_lang = item.get("lang") or ""
                            if chosen_lang not in ("uz", "ru", "en"):
                                SESSION.post(api(t, "answerCallbackQuery"), json={"callback_query_id": cb["id"], "text": "Pick a language first"}, timeout=10)
                            else:
                                tier = consume_credit(conn, cb_uid, today_uz(), kind="pdf")
                                if not tier:
                                    SESSION.post(api(t, "answerCallbackQuery"), json={"callback_query_id": cb["id"], "text": "Limit reached"}, timeout=10)
                                    send_msg(t, cid, "Daily free limit reached! Upgrade with Stars or `/invite` a friend:", buy_kb())
                                else:
                                    SESSION.post(api(t, "answerCallbackQuery"), json={"callback_query_id": cb["id"], "text": "Starting audiobook..."}, timeout=10)
                                    pending_pdfs.pop(cb_uid, None)
                                    active_pdf_users.add(cb_uid)
                                    is_male_pdf = data == "pdf:go:m"
                                    threading.Thread(
                                        target=run_pdf_audiobook_worker,
                                        args=(
                                            t, gk, bu, cb_uid, cid, mid,
                                            item["book"], chosen_lang, is_male_pdf,
                                            item.get("vibe", "classic"), item.get("book_vibe"),
                                            active_pdf_users,
                                        ),
                                        daemon=True,
                                    ).start()
                elif data.startswith("adm:") and cb_uid == oid:
                    SESSION.post(api(t, "answerCallbackQuery"), json={"callback_query_id": cb["id"]}, timeout=10)
                    mid = cb["message"]["message_id"]
                    today_cb = today_uz()
                    parts = data.split(":")
                    if data == "adm:dash":
                        edit_msg(t, cid, mid, format_admin_dashboard(conn, today_cb), admin_dashboard_kb(), parse_mode="HTML")
                    elif len(parts) == 3 and parts[1] in ("top", "new") and parts[2].isdigit():
                        txt_u, kb_u = format_admin_users_page(conn, today_cb, sort=parts[1], page=int(parts[2]))
                        edit_msg(t, cid, mid, txt_u, kb_u, parse_mode="HTML")
                    elif data == "adm:csv":
                        csv_bytes = export_users_csv(conn)
                        SESSION.post(
                            api(t, "sendDocument"),
                            data={"chat_id": cid, "caption": f"All users export ({today_cb})"},
                            files={"document": (f"uzscribe_users_{today_cb}.csv", csv_bytes, "text/csv")},
                            timeout=45,
                        )
                continue

            msg = upd.get("message")
            if not msg:
                continue
            cid = msg["chat"]["id"]
            u = msg.get("from", {})
            uid, uname, fname = u.get("id", cid), u.get("username", ""), u.get("first_name", "")
            now_dt = now_uz()
            now_iso = now_dt.isoformat(timespec="seconds")
            today = now_dt.date().isoformat()
            row = conn.execute("SELECT free_date, free_used, paid_credits, pro_until, referrals, lang FROM users WHERE user_id = ?", (uid,)).fetchone()
            if row is None:
                t0, ref_by, bonus = (msg.get("text") or "").strip(), None, 0
                if t0.startswith("/start ref_") and t0[11:].isdigit():
                    ref_by = int(t0[11:])
                    if ref_by != uid and conn.execute("SELECT 1 FROM users WHERE user_id = ?", (ref_by,)).fetchone():
                        bonus = REFERRAL_BONUS
                        conn.execute("UPDATE users SET paid_credits = paid_credits + ?, referrals = referrals + 1 WHERE user_id = ?", (REFERRAL_BONUS, ref_by))
                conn.execute(
                    "INSERT INTO users (user_id, username, first_name, free_date, free_used, paid_credits, referred_by, lang, created_at, last_active) VALUES (?, ?, ?, ?, 0, ?, ?, '', ?, ?)",
                    (uid, uname, fname, today, bonus, ref_by, now_iso, now_iso),
                )
                conn.commit()
                row = (today, 0, bonus, None, 0, "")
            elif row[0] != today:
                conn.execute("UPDATE users SET free_date = ?, free_used = 0, username = ?, first_name = ?, last_active = ? WHERE user_id = ?", (today, uname, fname, now_iso, uid))
                conn.commit()
                row = (today, 0, row[2], row[3], row[4], row[5])
            else:
                conn.execute("UPDATE users SET username = ?, first_name = ?, last_active = ? WHERE user_id = ?", (uname, fname, now_iso, uid))
                conn.commit()
            fu, pc, pu, refs, ulang = row[1], row[2], row[3], row[4], (row[5] or "")
            if ulang not in ("uz", "ru", "en"):
                ulang = ""
            pro = bool(pu and datetime.fromisoformat(pu) > now_dt)

            if msg.get("successful_payment"):
                sp = msg["successful_payment"]
                pid, stars = sp.get("invoice_payload", "pack_100"), int(sp.get("total_amount", 0))
                p = PACKS.get(pid, PACKS["pack_100"])
                if p["credits"]:
                    conn.execute("UPDATE users SET paid_credits = paid_credits + ?, stars_spent = stars_spent + ? WHERE user_id = ?", (p["credits"], stars, uid))
                if p["pro_days"]:
                    conn.execute("UPDATE users SET pro_until = ?, stars_spent = stars_spent + ? WHERE user_id = ?", ((now_dt + timedelta(days=p["pro_days"])).isoformat(timespec="seconds"), stars, uid))
                conn.commit()
                send_msg(t, cid, f"Payment received! Activated *{p['title']}*.")
                if oid:
                    send_msg(t, oid, f"CHA-CHING! +{stars} Stars ({p['title']}) from @{uname or uid}!")
                continue

            txt = (msg.get("text") or "").strip()
            if txt.startswith("/start"):
                send_msg(
                    t, cid,
                    f"🚀 <b>Meet @{bu} — Your Instant AI Voice &amp; Audiobook Assistant!</b>\n\n"
                    f"Tired of listening to long voice notes or reading long PDFs?\n\n"
                    f"<b>Just send a message — no setup needed:</b>\n\n"
                    f"1️⃣ <b>🎙 Voice → Text</b>\n"
                    f"Send or forward any voice note, audio, or video circle — get clean, readable text in 1 second.\n\n"
                    f"2️⃣ <b>🔊 Text → Realistic Voice</b>\n"
                    f"Just <b>type any text</b> right here and I'll turn it into natural speech!\n"
                    f"• Female voice: just send your text (or <code>/tts text</code>)\n"
                    f"• Male voice: <code>/tts_m your text</code>\n"
                    f"<i>(Typos &amp; commas are fixed automatically. Use <code>/tts_raw text</code> for exact text.)</i>\n\n"
                    f"3️⃣ <b>📚 PDF → Audiobook</b>\n"
                    f"Send any <b>.pdf</b> book or document — I'll clean it, split it into chapters, and send you ready-to-listen MP3 audiobook parts!\n\n"
                    f"🌍 <b>Auto-detects:</b> 🇺🇿 O'zbek • 🇷🇺 Русский • 🇬🇧 English\n"
                    f"🎁 <b>Free every day:</b> <b>{FREE_DAILY_LIMIT} free uses/day</b> + <b>+{REFERRAL_BONUS} bonus credits</b> per friend (/invite)\n\n"
                    f"⚡ <b>Commands:</b> /help • /lang • /balance • /invite • /buy\n\n"
                    f"👇 <b>Try it now — send a voice note, type any text, or upload a PDF!</b>",
                    parse_mode="HTML",
                )
                continue
            if txt.startswith("/help"):
                send_msg(t, cid, LANG_READY_MSG.get(ulang, LANG_READY_MSG["en"]), parse_mode="HTML")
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
                parts = txt.split()
                sub = parts[1].lower() if len(parts) > 1 else ""
                if sub == "user" and len(parts) >= 3 and parts[2].lstrip("-").isdigit():
                    send_msg(t, cid, format_admin_user_detail(conn, int(parts[2]), today), parse_mode="HTML")
                elif sub == "add" and len(parts) >= 4 and parts[2].lstrip("-").isdigit() and parts[3].lstrip("-").isdigit():
                    target_id, delta = int(parts[2]), int(parts[3])
                    cur = conn.execute(
                        "UPDATE users SET paid_credits = CASE WHEN paid_credits + ? < 0 THEN 0 ELSE paid_credits + ? END WHERE user_id = ?",
                        (delta, delta, target_id),
                    )
                    conn.commit()
                    if cur.rowcount:
                        send_msg(t, cid, f"✅ Updated credits for <code>{target_id}</code> by <code>{delta:+d}</code>.\n\n{format_admin_user_detail(conn, target_id, today)}", parse_mode="HTML")
                    else:
                        send_msg(t, cid, f"❌ User <code>{target_id}</code> not found.", parse_mode="HTML")
                elif sub == "pro" and len(parts) >= 4 and parts[2].lstrip("-").isdigit() and parts[3].isdigit():
                    target_id, days = int(parts[2]), int(parts[3])
                    until_iso = (now_dt + timedelta(days=days)).isoformat(timespec="seconds") if days > 0 else None
                    cur = conn.execute("UPDATE users SET pro_until = ? WHERE user_id = ?", (until_iso, target_id))
                    conn.commit()
                    if cur.rowcount:
                        status_txt = f"Pro granted for <b>{days} days</b>" if days > 0 else "Pro revoked"
                        send_msg(t, cid, f"✅ {status_txt} for <code>{target_id}</code>.\n\n{format_admin_user_detail(conn, target_id, today)}", parse_mode="HTML")
                    else:
                        send_msg(t, cid, f"❌ User <code>{target_id}</code> not found.", parse_mode="HTML")
                elif sub == "broadcast" and len(txt.split(None, 2)) >= 3:
                    bmsg = txt.split(None, 2)[2].strip()
                    uids = [r[0] for r in conn.execute("SELECT user_id FROM users ORDER BY user_id ASC").fetchall()]
                    ok_cnt, fail_cnt = 0, 0
                    for target_id in uids:
                        try:
                            if send_msg(t, target_id, bmsg, parse_mode="HTML"):
                                ok_cnt += 1
                            else:
                                fail_cnt += 1
                        except Exception:
                            fail_cnt += 1
                    send_msg(t, cid, f"📣 <b>Broadcast complete:</b>\n• Delivered: <code>{ok_cnt}</code>\n• Failed/blocked: <code>{fail_cnt}</code>", parse_mode="HTML")
                elif sub == "gift" and len(parts) >= 4 and parts[2].isdigit():
                    credits = int(parts[2])
                    gmsg = txt.split(None, 3)[3].strip()
                    uids = [r[0] for r in conn.execute("SELECT user_id FROM users ORDER BY user_id ASC").fetchall()]
                    ok_cnt, fail_cnt = 0, 0
                    for target_id in uids:
                        try:
                            if send_msg(t, target_id, gmsg, parse_mode="HTML"):
                                conn.execute("UPDATE users SET paid_credits = paid_credits + ? WHERE user_id = ?", (credits, target_id))
                                ok_cnt += 1
                            else:
                                fail_cnt += 1
                        except Exception:
                            fail_cnt += 1
                    conn.commit()
                    send_msg(t, cid, f"🎁 <b>Gift broadcast complete (+{credits} credits):</b>\n• Delivered &amp; gifted: <code>{ok_cnt}</code>\n• Failed/blocked: <code>{fail_cnt}</code>", parse_mode="HTML")
                elif sub == "gift_ids" and len(parts) >= 4 and parts[2].isdigit() and "|" in txt:
                    credits = int(parts[2])
                    rest = txt.split(None, 3)[3]
                    ids_part, gmsg = rest.split("|", 1)
                    gmsg = gmsg.strip()
                    raw_ids = [int(x) for x in re.findall(r"\d+", ids_part)]
                    seen_ids = list(dict.fromkeys(raw_ids))
                    ok_cnt, new_cnt, fail_cnt = 0, 0, 0
                    for target_id in seen_ids:
                        try:
                            if send_msg(t, target_id, gmsg, parse_mode="HTML"):
                                exists = conn.execute("SELECT 1 FROM users WHERE user_id = ?", (target_id,)).fetchone()
                                if exists:
                                    conn.execute("UPDATE users SET paid_credits = paid_credits + ? WHERE user_id = ?", (credits, target_id))
                                else:
                                    conn.execute(
                                        "INSERT INTO users (user_id, username, first_name, free_date, free_used, paid_credits, referred_by, lang, created_at, last_active) VALUES (?, '', '', ?, 0, ?, NULL, '', ?, ?)",
                                        (target_id, today, credits, now_iso, now_iso),
                                    )
                                    new_cnt += 1
                                ok_cnt += 1
                            else:
                                fail_cnt += 1
                        except Exception:
                            fail_cnt += 1
                    conn.commit()
                    send_msg(
                        t, cid,
                        f"🎁 <b>Gift IDs complete (+{credits} credits):</b>\n"
                        f"• Delivered &amp; gifted: <code>{ok_cnt}</code> (new saved: <code>{new_cnt}</code>)\n"
                        f"• Failed/blocked (not added): <code>{fail_cnt}</code>",
                        parse_mode="HTML",
                    )
                elif sub == "all":
                    txt_u, kb_u = format_admin_users_page(conn, today, sort="top", page=1)
                    send_msg(t, cid, txt_u, kb_u, parse_mode="HTML")
                else:
                    send_msg(t, cid, format_admin_dashboard(conn, today), admin_dashboard_kb(), parse_mode="HTML")
                continue
            if txt.startswith("/tts"):
                cmd = txt.split(None, 1)[0].lower()
                is_male = cmd.startswith("/tts_m")
                is_raw = cmd.startswith("/tts_raw")
                body = txt.split(None, 1)[1].strip() if " " in txt else ""
                if not body:
                    send_msg(t, cid, "Just send any text for female voice, or `/tts_m your text` for male voice (`/tts_raw` for exact text).")
                    continue
                detected_lang = detect_tts_lang(gk, body)
                if not detected_lang:
                    pending_jobs[uid] = ("tts", body, is_male, is_raw)
                    send_msg(t, cid, "Which language should I read this text in? Choose below:", tts_lang_kb())
                    continue
                run_tts_job(t, gk, bu, conn, uid, cid, today, body, detected_lang, is_male, is_raw)
                continue

            if txt and not txt.startswith("/"):
                detected_lang = detect_tts_lang(gk, txt)
                if not detected_lang:
                    pending_jobs[uid] = ("tts", txt, False, False)
                    send_msg(t, cid, "Which language should I read this text in? Choose below:", tts_lang_kb())
                    continue
                run_tts_job(t, gk, bu, conn, uid, cid, today, txt, detected_lang, False, False)
                continue

            doc = msg.get("document")
            if doc:
                doc_name = (doc.get("file_name") or "").strip()
                doc_mime = (doc.get("mime_type") or "").lower()
                is_pdf = doc_name.lower().endswith(".pdf") or doc_mime == "application/pdf"
                if is_pdf:
                    if extract_pdf_book is None or synthesize_chapter_mp3 is None:
                        send_msg(t, cid, "❌ PDF audiobook engine is not installed on this server yet.")
                        continue
                    if uid in active_pdf_users:
                        send_msg(t, cid, "⏳ Your previous PDF audiobook is still generating. Please wait until it finishes!")
                        continue
                    fsize = int(doc.get("file_size") or 0)
                    if fsize > 20 * 1024 * 1024:
                        send_msg(t, cid, "❌ Telegram bots can only download files up to <b>20 MB</b>. Please send a smaller PDF.", parse_mode="HTML")
                        continue
                    status_mid = send_msg_id(t, cid, f"📖 Reading <b>{html.escape(doc_name or 'your PDF')}</b>...", parse_mode="HTML")
                    try:
                        fp = SESSION.get(api(t, "getFile"), params={"file_id": doc["file_id"]}, timeout=20).json()["result"]["file_path"]
                        pdf_bytes = SESSION.get(f"https://api.telegram.org/file/bot{t}/{fp}", timeout=60).content
                        book = extract_pdf_book(pdf_bytes, fallback_title=doc_name or "Audiobook", ocr_api_key=ocr_key)
                        detected_lang = detect_tts_lang(gk, book.sample_text)
                        bv = (
                            generate_book_vibe(
                                book,
                                detected_lang,
                                lambda sp, up: groq_llm(gk, sp, up, model="openai/gpt-oss-120b", tag="text", temperature=0.3),
                            )
                            if detected_lang in ("uz", "ru", "en")
                            else None
                        )
                        rec_vibe = bv.recommended_vibe if bv else "classic"
                        pending_pdfs[uid] = {"book": book, "lang": detected_lang, "vibe": rec_vibe, "book_vibe": bv}
                        ptxt, pkb = format_pdf_preview(book, detected_lang, rec_vibe, bv)
                        if status_mid:
                            edit_msg(t, cid, status_mid, ptxt, pkb, parse_mode="HTML")
                        else:
                            send_msg(t, cid, ptxt, pkb, parse_mode="HTML")
                    except ValueError as ve:
                        err_txt = f"❌ {html.escape(str(ve))}"
                        if status_mid:
                            edit_msg(t, cid, status_mid, err_txt, parse_mode="HTML")
                        else:
                            send_msg(t, cid, err_txt, parse_mode="HTML")
                    except Exception as e:
                        print(f"[render] pdf parse err: {e}", flush=True)
                        err_txt = "❌ Could not process this PDF — please try another file."
                        if status_mid:
                            edit_msg(t, cid, status_mid, err_txt, parse_mode="HTML")
                        else:
                            send_msg(t, cid, err_txt, parse_mode="HTML")
                    continue

            media = msg.get("voice") or msg.get("audio") or msg.get("video_note")
            if media:
                run_stt_job(t, gk, bu, conn, uid, cid, today, media["file_id"], ulang or "auto")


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
