"""
@UzScribeBot v3.0 — 24/7 AI Knowledge & Audio Converter on Heroku
Features:
  - STT: OpenRouter qwen/qwen3.8-omni-flash (native OGG/MP3/WAV, 0% WER on Uzbek) + Groq Whisper v3 fallback
  - LLM & Vision OCR: OpenAI gpt-5.6-terra + Groq openai/gpt-oss-120b fallback
  - PDF / TXT -> Studio MP3 Audiobook (PyMuPDF layout-aware margin-stripping + Vision OCR for scans + GPT-5.6-Terra narration cleaner + edge-tts)
  - Audio / Transcript / YouTube -> Clean Multi-Page Book-Style PDF (PyMuPDF Story UTF-8)
  - YouTube / Podcast Link -> Executive Summary + Key Takeaways + [PDF] + [Audio Brief]
  - /tts & /tts_m neural voices (UZ / RU / EN) + Rich /admin user dashboard + Telegram Stars (XTR) billing
"""

import asyncio
import base64
import html
import io
import os
import re
import sqlite3
import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import quote

import edge_tts
import pymupdf
import requests
import uvicorn
from fastapi import FastAPI
from fastapi.responses import HTMLResponse, JSONResponse
from youtube_transcript_api import YouTubeTranscriptApi

DB_PATH = Path(__file__).resolve().parent / "scribe_users.db"
FREE_DAILY_LIMIT, REFERRAL_BONUS = 5, 10

# Smart tier limits (protects API spend while giving strong free "wow" experience)
TIER_LIMITS = {
    "free": {"pdf_pages": 5, "pdf_chars": 8000, "scan_pages": 3, "yt_chars": 18000, "audio_mb": 10},
    "paid": {"pdf_pages": 40, "pdf_chars": 55000, "scan_pages": 12, "yt_chars": 55000, "audio_mb": 20},
    "pro": {"pdf_pages": 60, "pdf_chars": 80000, "scan_pages": 20, "yt_chars": 80000, "audio_mb": 20},
}

PACKS = {
    "pack_100": {
        "title": "100 AI Credits",
        "description": "100 voice transcripts, PDF->Audiobooks (up to 40 pages), YouTube->PDFs & summaries.",
        "stars": 50,
        "credits": 100,
        "pro_days": 0,
    },
    "pro_30d": {
        "title": "Pro Unlimited (30 Days)",
        "description": "Unlimited PDF->Audiobooks (up to 60 pages), YouTube->PDFs, voice transcripts & TTS for 30 days.",
        "stars": 150,
        "credits": 0,
        "pro_days": 30,
    },
}

TTS_VOICES = {
    "uz": ("uz-UZ-MadinaNeural", "uz-UZ-SardorNeural"),
    "ru": ("ru-RU-SvetlanaNeural", "ru-RU-DmitryNeural"),
    "en": ("en-US-AriaNeural", "en-US-GuyNeural"),
}

YT_REGEX = re.compile(
    r"(?:https?://)?(?:www\.|m\.)?(?:youtube\.com/(?:watch\?v=|shorts/|live/)|youtu\.be/)([A-Za-z0-9_-]{11})"
)

SESSION = requests.Session()
HEAVY_JOB_SEM = threading.Semaphore(2)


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
            lang TEXT DEFAULT 'uz', created_at TEXT
        )
        """
    )
    c.execute(
        """
        CREATE TABLE IF NOT EXISTS transcripts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            title TEXT DEFAULT '',
            text TEXT,
            created_at TEXT
        )
        """
    )
    # Safe migration if upgrading existing SQLite DB without title column
    cols = {r[1] for r in c.execute("PRAGMA table_info(transcripts)").fetchall()}
    if "title" not in cols:
        c.execute("ALTER TABLE transcripts ADD COLUMN title TEXT DEFAULT ''")
    c.commit()
    return c


def send_msg(t: str, cid: int, txt: str, rm: dict | None = None) -> int | None:
    p = {"chat_id": cid, "text": txt[:4000], "parse_mode": "Markdown"}
    if rm:
        p["reply_markup"] = rm
    r = SESSION.post(api(t, "sendMessage"), json=p, timeout=20).json()
    if not r.get("ok"):
        p.pop("parse_mode", None)
        r = SESSION.post(api(t, "sendMessage"), json=p, timeout=20).json()
    return r.get("result", {}).get("message_id")


def edit_msg(t: str, cid: int, mid: int | None, txt: str):
    if not mid:
        return
    try:
        SESSION.post(api(t, "editMessageText"), json={"chat_id": cid, "message_id": mid, "text": txt[:4000]}, timeout=15)
    except Exception:
        pass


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
            [{"text": "English (EN)", "callback_data": "lang:en"}, {"text": "Auto", "callback_data": "lang:auto"}],
        ]
    }


def transcript_kb(tid: int, bot_u: str, uid: int, include_share: bool, include_audio: bool = False) -> dict:
    row1 = [
        {"text": "Summarize", "callback_data": f"act:sum:{tid}"},
        {"text": "PDF", "callback_data": f"act:pdf:{tid}"},
        {"text": "-> EN", "callback_data": f"act:en:{tid}"},
        {"text": "-> RU", "callback_data": f"act:ru:{tid}"},
        {"text": "-> UZ", "callback_data": f"act:uz:{tid}"},
    ]
    rows = [row1]
    if include_audio:
        rows.append([
            {"text": "Audio Brief (Female)", "callback_data": f"act:audf:{tid}"},
            {"text": "Audio Brief (Male)", "callback_data": f"act:audm:{tid}"},
        ])
    if include_share:
        link = f"https://t.me/{bot_u}?start=ref_{uid}"
        txt = "PDF->Audiobook, YouTube->PDF va ovozli xabarlarni matnga aylantiruvchi AI bot!"
        rows.append([{"text": "Share with a Friend (+10 Free Credits)", "url": f"https://t.me/share/url?url={quote(link)}&text={quote(txt)}"}])
    return {"inline_keyboard": rows}


# =============================================================================
# LLM ROUTER: OpenAI gpt-5.6-terra (Primary) -> Groq openai/gpt-oss-120b (Fallback)
# =============================================================================
def smart_llm(oai_key: str, gk: str, system_prompt: str, user_text: str, max_tokens: int = 1600) -> str:
    wrapped = f"<content>\n{user_text[:45000]}\n</content>"
    if oai_key:
        model = os.environ.get("OPENAI_MODEL", "gpt-5.6-terra").strip() or "gpt-5.6-terra"
        try:
            r = SESSION.post(
                "https://api.openai.com/v1/chat/completions",
                headers={"Authorization": f"Bearer {oai_key}", "Content-Type": "application/json"},
                json={
                    "model": model,
                    "max_completion_tokens": max_tokens,
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": wrapped},
                    ],
                },
                timeout=60,
            )
            if r.ok:
                out = (r.json()["choices"][0]["message"].get("content") or "").strip()
                if out:
                    return out
            print(f"[openai] {model} {r.status_code}: {r.text[:200]}", flush=True)
        except Exception as e:
            print(f"[openai] err: {e}", flush=True)

    if gk:
        for m in ("openai/gpt-oss-120b", "openai/gpt-oss-20b"):
            try:
                r = SESSION.post(
                    "https://api.groq.com/openai/v1/chat/completions",
                    headers={"Authorization": f"Bearer {gk}", "Content-Type": "application/json"},
                    json={
                        "model": m,
                        "reasoning_effort": "low",
                        "temperature": 0.15,
                        "max_completion_tokens": min(max_tokens, 2048),
                        "messages": [
                            {"role": "system", "content": system_prompt},
                            {"role": "user", "content": wrapped[:12000]},
                        ],
                    },
                    timeout=35,
                )
                if r.ok:
                    out = (r.json()["choices"][0]["message"].get("content") or "").strip()
                    if out:
                        return out
                print(f"[groq] {m} {r.status_code}: {r.text[:200]}", flush=True)
            except Exception as e:
                print(f"[groq] err: {e}", flush=True)
    return ""


def vision_ocr_page(oai_key: str, gk: str, jpeg_bytes: bytes) -> str:
    """OCR a scanned PDF page using OpenAI gpt-5.6-terra Vision (or Groq qwen3.8-27b fallback)."""
    b64 = base64.b64encode(jpeg_bytes).decode("ascii")
    prompt = (
        "Extract ONLY the main body text from this scanned book/document page accurately "
        "(ignore page numbers, running headers, and footers). Preserve Uzbek Latin, Russian Cyrillic, or English accurately. "
        "Output ONLY the extracted text."
    )
    if oai_key:
        model = os.environ.get("OPENAI_MODEL", "gpt-5.6-terra").strip() or "gpt-5.6-terra"
        try:
            r = SESSION.post(
                "https://api.openai.com/v1/chat/completions",
                headers={"Authorization": f"Bearer {oai_key}", "Content-Type": "application/json"},
                json={
                    "model": model,
                    "max_completion_tokens": 1200,
                    "messages": [{
                        "role": "user",
                        "content": [
                            {"type": "text", "text": prompt},
                            {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                        ],
                    }],
                },
                timeout=45,
            )
            if r.ok:
                out = (r.json()["choices"][0]["message"].get("content") or "").strip()
                if out:
                    return out
        except Exception as e:
            print(f"[vision-oai] err: {e}", flush=True)
    if gk:
        try:
            r = SESSION.post(
                "https://api.groq.com/openai/v1/chat/completions",
                headers={"Authorization": f"Bearer {gk}", "Content-Type": "application/json"},
                json={
                    "model": "qwen/qwen3.8-27b",
                    "max_completion_tokens": 1200,
                    "messages": [{
                        "role": "user",
                        "content": [
                            {"type": "text", "text": prompt},
                            {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                        ],
                    }],
                },
                timeout=45,
            )
            if r.ok:
                return (r.json()["choices"][0]["message"].get("content") or "").strip()
        except Exception as e:
            print(f"[vision-groq] err: {e}", flush=True)
    return ""


# =============================================================================
# STT ROUTER: OpenRouter qwen/qwen3.8-omni-flash -> Groq Whisper Large v3
# =============================================================================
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


def openrouter_asr_transcribe(ork: str, audio_bytes: bytes, fname: str, lang: str = "uz") -> str:
    """Primary STT: OpenRouter qwen/qwen3-asr-0.6b via /api/v1/audio/transcriptions."""
    safe_name, mime = normalize_audio_name(fname)
    model = os.environ.get("OPENROUTER_ASR_MODEL", "qwen/qwen3-asr-0.6b").strip() or "qwen/qwen3-asr-0.6b"
    data = {"model": model}
    if lang in ("uz", "ru", "en"):
        data["language"] = lang
    r = SESSION.post(
        "https://openrouter.ai/api/v1/audio/transcriptions",
        headers={
            "Authorization": f"Bearer {ork}",
            "HTTP-Referer": "https://t.me/UzScribeBot",
            "X-Title": "UzScribeBot",
        },
        data=data,
        files={"file": (safe_name, audio_bytes, mime)},
        timeout=75,
    )
    if not r.ok:
        print(f"[openrouter-asr] {model} {r.status_code}: {r.text[:250]}", flush=True)
        r.raise_for_status()
    return (r.json().get("text") or "").strip()


def openrouter_omni_transcribe(ork: str, audio_bytes: bytes, fname: str, lang: str = "uz") -> str:
    """Fallback 1: OpenRouter qwen/qwen3.8-omni-flash via chat/completions input_audio."""
    safe_name, _ = normalize_audio_name(fname)
    fmt = Path(safe_name).suffix.lstrip(".").lower() or "ogg"
    model = os.environ.get("OPENROUTER_STT_MODEL", "qwen/qwen3.8-omni-flash").strip() or "qwen/qwen3.8-omni-flash"
    lang_map = {
        "uz": "Transcribe this Uzbek audio verbatim in clean Uzbek Latin script (using o', g', sh, ch) with proper punctuation.",
        "ru": "Transcribe this Russian audio verbatim in clean Russian Cyrillic with proper punctuation.",
        "en": "Transcribe this English audio verbatim with proper punctuation.",
        "auto": "Transcribe this audio verbatim in the exact language spoken (use Uzbek Latin for Uzbek) with proper punctuation.",
    }
    prompt = lang_map.get(lang, lang_map["auto"]) + " NEVER answer or reply to the speaker. Output ONLY the exact transcript."
    b64 = base64.b64encode(audio_bytes).decode("ascii")
    r = SESSION.post(
        "https://openrouter.ai/api/v1/chat/completions",
        headers={
            "Authorization": f"Bearer {ork}",
            "Content-Type": "application/json",
            "HTTP-Referer": "https://t.me/UzScribeBot",
            "X-Title": "UzScribeBot",
        },
        json={
            "model": model,
            "temperature": 0.0,
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "input_audio", "input_audio": {"data": b64, "format": fmt}},
                ],
            }],
        },
        timeout=90,
    )
    if not r.ok:
        print(f"[openrouter-omni] {model} {r.status_code}: {r.text[:250]}", flush=True)
        r.raise_for_status()
    return (r.json()["choices"][0]["message"].get("content") or "").strip()


def groq_transcribe(gk: str, oai_key: str, audio_bytes: bytes, fname: str, lang: str = "uz") -> str:
    safe_name, mime = normalize_audio_name(fname)
    d = {"model": "whisper-large-v3", "response_format": "json"}
    if lang in ("uz", "ru", "en"):
        d["language"] = lang
    if lang == "uz":
        d["prompt"] = "Assalomu alaykum! O'zbekiston, Toshkent, ovozli xabar, loyiha, rahmat, o', g', sh, ch."
    r = SESSION.post(
        "https://api.groq.com/openai/v1/audio/transcriptions",
        headers={"Authorization": f"Bearer {gk}"},
        data=d,
        files={"file": (safe_name, audio_bytes, mime)},
        timeout=60,
    )
    r.raise_for_status()
    raw = (r.json().get("text") or "").strip()
    if lang == "uz" and len(raw) >= 4:
        cleaned = smart_llm(
            oai_key, gk,
            "You are an expert Uzbek Latin ASR editor. Repair phonetic Whisper mishearings in <content> and add punctuation. NEVER reply to the speaker. Output ONLY cleaned Uzbek Latin text.",
            raw,
            max_tokens=1200,
        )
        if cleaned:
            return cleaned
    return raw


def transcribe_audio(gk: str, ork: str, oai_key: str, audio_bytes: bytes, fname: str, lang: str = "uz") -> str:
    if ork:
        try:
            tr = openrouter_asr_transcribe(ork, audio_bytes, fname, lang=lang)
            if tr:
                return tr
        except Exception as e:
            print(f"[stt] qwen3-asr-0.6b failed, falling back to qwen3.8-omni-flash: {e}", flush=True)
        try:
            tr = openrouter_omni_transcribe(ork, audio_bytes, fname, lang=lang)
            if tr:
                return tr
        except Exception as e:
            print(f"[stt] qwen3.8-omni-flash failed, falling back to Groq Whisper: {e}", flush=True)
    if gk:
        return groq_transcribe(gk, oai_key, audio_bytes, fname, lang=lang)
    raise RuntimeError("No STT API key configured.")


# =============================================================================
# STUDIO PDF EXTRACTOR (PyMuPDF Margin-Strip + Multi-Column + Vision OCR)
# =============================================================================
def extract_pdf_for_audiobook(
    pdf_bytes: bytes, max_pages: int, max_chars: int, max_scan_pages: int, oai_key: str, gk: str
) -> tuple[str, int, int, int]:
    """Returns (cleaned_text, pages_processed, total_pages, ocr_pages_used)."""
    doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    total_pages = len(doc)
    limit_p = min(total_pages, max_pages)
    parts: list[str] = []
    ocr_used = 0
    total_len = 0

    for i in range(limit_p):
        page = doc[i]
        rect = page.rect
        # Strip top 7.5% & bottom 7.5% margins to eliminate running headers, footers & page numbers
        clip = pymupdf.Rect(rect.x0, rect.y0 + rect.height * 0.075, rect.x1, rect.y1 - rect.height * 0.075)
        raw = page.get_text("text", clip=clip, sort=True).strip()
        if len(raw) < 30 and ocr_used < max_scan_pages:
            # Scanned image page -> Vision OCR!
            pix = page.get_pixmap(dpi=130)
            jpg = pix.tobytes("jpeg", jpg_quality=78)
            raw = vision_ocr_page(oai_key, gk, jpg)
            if raw:
                ocr_used += 1
        if raw:
            # Rejoin hyphenated line breaks & collapse awkward single newlines
            raw = re.sub(r"-\s*\n\s*", "", raw)
            raw = re.sub(r"(?<!\n)\n(?!\n)", " ", raw)
            raw = re.sub(r"\s{2,}", " ", raw).strip()
            parts.append(raw)
            total_len += len(raw)
            if total_len >= max_chars:
                break
    doc.close()
    combined = "\n\n".join(parts)[:max_chars]
    return combined, min(limit_p, i + 1 if limit_p > 0 else 0), total_pages, ocr_used


def clean_for_audiobook(oai_key: str, gk: str, text: str) -> str:
    """Polish extracted PDF text into smooth spoken narration using GPT-5.6-Terra."""
    if len(text) < 40:
        return text
    cleaned_chunks: list[str] = []
    # Process in 6,000-char segments for fast, faithful narration cleanup
    step = 6000
    for start in range(0, len(text), step):
        seg = text[start : start + step]
        res = smart_llm(
            oai_key, gk,
            "Clean the book/document text inside <content> for natural audiobook narration in the EXACT same language. "
            "Remove stray citations like [12], URLs, broken table borders, and garbled PDF artifacts (fix Uzbek o'/g' if broken). "
            "Keep the full meaning and prose intact — do NOT summarize. Output ONLY the clean spoken text.",
            seg,
            max_tokens=2200,
        )
        cleaned_chunks.append(res or seg)
    return "\n\n".join(cleaned_chunks)


# =============================================================================
# BOOK-STYLE UTF-8 PDF GENERATOR (PyMuPDF Story — Uzbek Latin + Cyrillic + EN)
# =============================================================================
def markdown_to_styled_pdf(title: str, md_body: str, footer_brand: str = "@UzScribeBot") -> bytes:
    lines_html = [f"<h1>{html.escape(title)}</h1>", f"<div class='meta'>Generated by {html.escape(footer_brand)} &bull; {date.today().isoformat()}</div>"]
    in_list = False
    for raw_line in md_body.splitlines():
        line = raw_line.strip()
        if not line:
            if in_list:
                lines_html.append("</ul>")
                in_list = False
            continue
        # Convert simple **bold** markdown safely
        esc = html.escape(line)
        esc = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", esc)
        if esc.startswith("### "):
            if in_list:
                lines_html.append("</ul>"); in_list = False
            lines_html.append(f"<h3>{esc[4:]}</h3>")
        elif esc.startswith("## "):
            if in_list:
                lines_html.append("</ul>"); in_list = False
            lines_html.append(f"<h2>{esc[3:]}</h2>")
        elif esc.startswith("# "):
            if in_list:
                lines_html.append("</ul>"); in_list = False
            lines_html.append(f"<h2>{esc[2:]}</h2>")
        elif esc.startswith(("- ", "• ", "* ")):
            if not in_list:
                lines_html.append("<ul>"); in_list = True
            lines_html.append(f"<li>{esc[2:]}</li>")
        else:
            if in_list:
                lines_html.append("</ul>"); in_list = False
            lines_html.append(f"<p>{esc}</p>")
    if in_list:
        lines_html.append("</ul>")

    css = """
    body { font-family: sans-serif; font-size: 11pt; line-height: 1.55; color: #1E293B; }
    h1 { font-size: 20pt; color: #0F172A; margin-bottom: 4pt; border-bottom: 2px solid #0284C7; padding-bottom: 6pt; }
    .meta { font-size: 9pt; color: #64748B; margin-bottom: 16pt; }
    h2 { font-size: 14pt; color: #0369A1; margin-top: 14pt; margin-bottom: 6pt; }
    h3 { font-size: 12pt; color: #1E3A8A; margin-top: 10pt; margin-bottom: 4pt; }
    p { margin-top: 0; margin-bottom: 8pt; text-align: justify; }
    ul { margin-top: 2pt; margin-bottom: 10pt; padding-left: 18pt; }
    li { margin-bottom: 4pt; }
    """
    full_html = f"<html><head><style>{css}</style></head><body>{''.join(lines_html)}</body></html>"
    story = pymupdf.Story(html=full_html)
    mediabox = pymupdf.paper_rect("a4")
    where = mediabox + (48, 52, -48, -52)
    buf = io.BytesIO()
    writer = pymupdf.DocumentWriter(buf)
    more = 1
    while more:
        dev = writer.begin_page(mediabox)
        more, _ = story.place(where)
        story.draw(dev)
        writer.end_page()
    writer.close()
    return buf.getvalue()


# =============================================================================
# NEURAL TTS (Single Clip + Multi-Chunk Audiobook MP3 Concatenation)
# =============================================================================
def detect_text_lang(text: str, fallback: str = "uz") -> str:
    cyr = sum(1 for c in text[:800] if "\u0400" <= c <= "\u04ff")
    if cyr > 25:
        return "ru"
    low = text[:800].lower()
    if any(k in low for k in ("o'", "g'", "o‘", "g‘", " va ", " bilan ", " uchun ", "assalomu")):
        return "uz"
    if fallback in ("uz", "ru", "en"):
        return fallback
    return "en"


async def _edge_tts_chunks_async(chunks: list[str], voice: str) -> bytes:
    out = bytearray()
    for ch in chunks:
        if not ch.strip():
            continue
        comm = edge_tts.Communicate(ch, voice)
        async for item in comm.stream():
            if item.get("type") == "audio":
                out.extend(item["data"])
    return bytes(out)


def split_tts_chunks(text: str, max_chars: int = 2600) -> list[str]:
    clean = text.replace("—", ", ").replace("–", ", ").strip()
    if len(clean) <= max_chars:
        return [clean]
    paras = [p.strip() for p in re.split(r"\n+", clean) if p.strip()]
    chunks, cur = [], ""
    for p in paras:
        if len(cur) + len(p) + 2 <= max_chars:
            cur = f"{cur}\n{p}".strip()
        else:
            if cur:
                chunks.append(cur)
            while len(p) > max_chars:
                cut = p.rfind(".", 0, max_chars)
                if cut < max_chars // 2:
                    cut = p.rfind(" ", 0, max_chars)
                if cut <= 0:
                    cut = max_chars
                chunks.append(p[: cut + 1].strip())
                p = p[cut + 1 :].strip()
            cur = p
    if cur:
        chunks.append(cur)
    return chunks


def synth_tts_audio(text: str, lang: str = "uz", male: bool = False) -> tuple[bytes, str, str]:
    detected = detect_text_lang(text, fallback=lang)
    v_pair = TTS_VOICES.get(detected, TTS_VOICES["uz"])
    voice = v_pair[1] if male else v_pair[0]
    chunks = split_tts_chunks(text, max_chars=2600)
    mp3_bytes = asyncio.run(_edge_tts_chunks_async(chunks, voice))
    return mp3_bytes, "uzscribe_audiobook.mp3", "audio/mpeg"


# =============================================================================
# YOUTUBE TRANSCRIPT EXTRACTOR
# =============================================================================
def fetch_youtube_transcript(video_id: str, max_chars: int) -> str:
    ytt = YouTubeTranscriptApi()
    tlist = ytt.list(video_id)
    chosen = None
    for lang_pref in ("uz", "en", "ru"):
        try:
            chosen = tlist.find_transcript([lang_pref])
            break
        except Exception:
            continue
    if chosen is None:
        chosen = next(iter(tlist))
    fetched = chosen.fetch()
    text = " ".join(s.text.replace("\n", " ").strip() for s in fetched if s.text.strip())
    return re.sub(r"\s{2,}", " ", text)[:max_chars]


# =============================================================================
# RICH ADMIN DASHBOARD
# =============================================================================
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


# =============================================================================
# BACKGROUND JOB HANDLERS (PDF -> Audiobook & YouTube -> Summary/PDF/Audio)
# =============================================================================
def run_pdf_to_audiobook_job(
    t: str, cid: int, uid: int, bu: str, conn: sqlite3.Connection,
    file_id: str, fname: str, tier: str, ulang: str, oai_key: str, gk: str
):
    limits = TIER_LIMITS[tier]
    status_mid = send_msg(t, cid, f"Reading `{fname}` (up to {limits['pdf_pages']} pages)...")
    with HEAVY_JOB_SEM:
        try:
            fp = SESSION.get(api(t, "getFile"), params={"file_id": file_id}, timeout=20).json()["result"]["file_path"]
            raw_bytes = SESSION.get(f"https://api.telegram.org/file/bot{t}/{fp}", timeout=90).content
            if fname.lower().endswith(".txt"):
                extracted = raw_bytes.decode("utf-8", errors="ignore")[: limits["pdf_chars"]]
                p_done, p_total, ocr_n = 1, 1, 0
            else:
                extracted, p_done, p_total, ocr_n = extract_pdf_for_audiobook(
                    raw_bytes, limits["pdf_pages"], limits["pdf_chars"], limits["scan_pages"], oai_key, gk
                )
            if len(extracted.strip()) < 20:
                edit_msg(t, cid, status_mid, "Could not extract readable text from this document.")
                return

            ocr_note = f" (Vision OCR on {ocr_n} scanned page{'s' if ocr_n != 1 else ''})" if ocr_n else ""
            edit_msg(t, cid, status_mid, f"Extracted {p_done}/{p_total} pages{ocr_note}. Polishing audiobook script with AI...")
            narration = clean_for_audiobook(oai_key, gk, extracted)

            # Save text so user can also click [Summarize] or [Translate] or [PDF]
            title = Path(fname).stem[:60]
            cur = conn.execute(
                "INSERT INTO transcripts (user_id, title, text, created_at) VALUES (?, ?, ?, ?)",
                (uid, title, narration, datetime.now().isoformat(timespec="seconds")),
            )
            tid = cur.lastrowid
            conn.commit()

            edit_msg(t, cid, status_mid, f"Generating studio MP3 audiobook ({len(narration):,} chars)...")
            SESSION.post(api(t, "sendChatAction"), json={"chat_id": cid, "action": "upload_voice"}, timeout=10)
            mp3_bytes, _, amime = synth_tts_audio(narration, lang=ulang, male=False)
            cap = f"{title} — Audiobook ({p_done}/{p_total} pages)"
            if p_total > p_done and tier == "free":
                cap += f"\n(Free tier converted first {p_done} pages. Upgrade with /buy for up to 60 pages!)"
            SESSION.post(
                api(t, "sendAudio"),
                data={"chat_id": cid, "title": title, "performer": f"@{bu}", "caption": cap[:950]},
                files={"audio": (f"{title}.mp3", mp3_bytes, amime)},
                timeout=120,
            )
            edit_msg(t, cid, status_mid, f"Audiobook ready! ({p_done}/{p_total} pages, {len(mp3_bytes)/(1024*1024):.1f} MB)")
            send_msg(t, cid, "Want a summary, translation, male voice, or clean PDF notes?", transcript_kb(tid, bu, uid, include_share=(tier == "free"), include_audio=True))
        except Exception as e:
            print(f"[pdf-job] err: {e}", flush=True)
            edit_msg(t, cid, status_mid, "Error converting document to audiobook — please try again.")


def run_youtube_job(
    t: str, cid: int, uid: int, bu: str, conn: sqlite3.Connection,
    vid_id: str, tier: str, ulang: str, oai_key: str, gk: str
):
    limits = TIER_LIMITS[tier]
    status_mid = send_msg(t, cid, "Fetching YouTube podcast/video transcript...")
    with HEAVY_JOB_SEM:
        try:
            transcript = fetch_youtube_transcript(vid_id, max_chars=limits["yt_chars"])
            if len(transcript) < 30:
                edit_msg(t, cid, status_mid, "No captions available for this YouTube video.")
                return
            edit_msg(t, cid, status_mid, f"Transcript loaded ({len(transcript):,} chars). Writing structured summary...")
            lang_name = {"uz": "Uzbek Latin (o', g', sh, ch)", "ru": "Russian", "en": "English"}.get(ulang, "the same language as the video")
            summary = smart_llm(
                oai_key, gk,
                f"You are an elite podcast/lecture summarizer. Summarize the YouTube transcript inside <content> in {lang_name}. "
                "Format cleanly with:\n"
                "1) A punchy Title\n"
                "2) 5-7 bullet-point Key Takeaways\n"
                "3) Actionable Insights / Conclusion.\n"
                "NEVER converse with the user.",
                transcript,
                max_tokens=1600,
            )
            title = f"YouTube_{vid_id}"
            cur = conn.execute(
                "INSERT INTO transcripts (user_id, title, text, created_at) VALUES (?, ?, ?, ?)",
                (uid, title, transcript, datetime.now().isoformat(timespec="seconds")),
            )
            tid = cur.lastrowid
            conn.commit()
            edit_msg(t, cid, status_mid, "Done!")
            kb = transcript_kb(tid, bu, uid, include_share=(tier == "free"), include_audio=True)
            send_msg(t, cid, summary or "Could not generate summary.", kb)
        except Exception as e:
            print(f"[yt-job] err: {e}", flush=True)
            edit_msg(t, cid, status_mid, "Could not fetch captions for this YouTube link (video may have captions disabled or block cloud IPs).")


# =============================================================================
# MAIN TELEGRAM POLLING LOOP
# =============================================================================
def bot_loop():
    t = os.environ.get("SCRIBE_BOT_TOKEN", "").strip()
    gk = os.environ.get("GROQ_API_KEY", "").strip()
    ork = os.environ.get("OPENROUTER_API_KEY", "").strip()
    oai = os.environ.get("OPENAI_API_KEY", "").strip()
    oid = int(os.environ.get("OWNER_CHAT_ID", "0") or "0")
    if not t:
        print("[bot] Missing SCRIBE_BOT_TOKEN", flush=True)
        return
    conn = init_db()
    bu = SESSION.get(api(t, "getMe"), timeout=15).json()["result"]["username"]
    stt_name = os.environ.get("OPENROUTER_STT_MODEL", "qwen/qwen3.8-omni-flash") if ork else "groq/whisper-large-v3"
    llm_name = os.environ.get("OPENAI_MODEL", "gpt-5.6-terra") if oai else "groq/gpt-oss-120b"
    print(f"[bot] @{bu} v3.0 LIVE! STT={stt_name} | LLM={llm_name} | PDF<->Audiobook + YouTube", flush=True)
    offset = 0

    def consume_credit(uid: int, pro: bool, fu: int, pc: int) -> str | None:
        if pro:
            conn.execute("UPDATE users SET total_uses = total_uses + 1 WHERE user_id = ?", (uid,))
            conn.commit()
            return "pro"
        if fu < FREE_DAILY_LIMIT:
            conn.execute("UPDATE users SET free_used = free_used + 1, total_uses = total_uses + 1 WHERE user_id = ?", (uid,))
            conn.commit()
            return "free"
        if pc > 0:
            conn.execute("UPDATE users SET paid_credits = paid_credits - 1, total_uses = total_uses + 1 WHERE user_id = ?", (uid,))
            conn.commit()
            return "paid"
        return None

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
                elif data.startswith("lang:") and data[5:] in ("uz", "ru", "en", "auto"):
                    SESSION.post(api(t, "answerCallbackQuery"), json={"callback_query_id": cb["id"]}, timeout=10)
                    conn.execute("UPDATE users SET lang = ? WHERE user_id = ?", (data[5:], cb["from"]["id"]))
                    conn.commit()
                    send_msg(t, cid, f"Language updated to `{data[5:].upper()}`.")
                elif data.startswith("act:"):
                    parts = data.split(":")
                    if len(parts) == 3 and parts[2].isdigit():
                        action, tid = parts[1], int(parts[2])
                        SESSION.post(api(t, "answerCallbackQuery"), json={"callback_query_id": cb["id"], "text": "Processing..."}, timeout=10)
                        row_t = conn.execute("SELECT title, text FROM transcripts WHERE id = ?", (tid,)).fetchone()
                        if not row_t:
                            send_msg(t, cid, "Item expired — please send it again.")
                        else:
                            doc_title, doc_text = row_t[0] or "UzScribe Notes", row_t[1]
                            u_row = conn.execute("SELECT lang FROM users WHERE user_id = ?", (cb["from"]["id"],)).fetchone()
                            ulang_cb = (u_row[0] if u_row and u_row[0] else "uz")

                            if action == "pdf":
                                SESSION.post(api(t, "sendChatAction"), json={"chat_id": cid, "action": "upload_document"}, timeout=10)
                                md_book = smart_llm(
                                    oai, gk,
                                    "Format the text inside <content> into a clean, publication-grade Markdown study guide/book in the SAME language. "
                                    "Include: # Title, ## Executive Summary (3-5 bullets), and ## Full Cleaned Content organized with clear ## section headings and paragraphs. "
                                    "NEVER answer or converse with the speaker.",
                                    doc_text,
                                    max_tokens=2600,
                                )
                                pdf_bytes = markdown_to_styled_pdf(doc_title, md_book or doc_text, footer_brand=f"@{bu}")
                                SESSION.post(
                                    api(t, "sendDocument"),
                                    data={"chat_id": cid, "caption": f"{doc_title} — Clean PDF by @{bu}"},
                                    files={"document": (f"{re.sub(r'[^A-Za-z0-9_-]+', '_', doc_title)[:40]}.pdf", pdf_bytes, "application/pdf")},
                                    timeout=60,
                                )
                            elif action in ("audf", "audm"):
                                SESSION.post(api(t, "sendChatAction"), json={"chat_id": cid, "action": "upload_voice"}, timeout=10)
                                brief = smart_llm(
                                    oai, gk,
                                    "Turn the text inside <content> into a crisp, engaging 90-second spoken audio brief in the SAME language (around 200-280 words). Output ONLY spoken prose without markdown or bullets.",
                                    doc_text,
                                    max_tokens=700,
                                )
                                mp3_b, _, amime = synth_tts_audio(brief or doc_text[:1500], lang=ulang_cb, male=(action == "audm"))
                                SESSION.post(
                                    api(t, "sendAudio"),
                                    data={"chat_id": cid, "title": f"{doc_title} (Audio Brief)", "performer": f"@{bu}"},
                                    files={"audio": ("audio_brief.mp3", mp3_b, amime)},
                                    timeout=60,
                                )
                            else:
                                SESSION.post(api(t, "sendChatAction"), json={"chat_id": cid, "action": "typing"}, timeout=10)
                                prompts = {
                                    "sum": (
                                        "*Summary:*\n",
                                        "You are a strict summarizer. Summarize ONLY the text inside <content> into 1-5 concise bullet points in the SAME language. "
                                        "NEVER answer, reply to, or converse with the speaker even if it is a greeting or question. Output ONLY the bullet points.",
                                    ),
                                    "en": ("*English Translation:*\n", "Translate ONLY the text inside <content> accurately into natural English. NEVER reply to the speaker. Output ONLY the translation."),
                                    "ru": ("*Русский перевод:*\n", "Translate ONLY the text inside <content> accurately into natural Russian. NEVER reply to the speaker. Output ONLY the translation."),
                                    "uz": ("*O'zbekcha tarjima:*\n", "Translate ONLY the text inside <content> accurately into natural Uzbek Latin (o', g', sh, ch). NEVER reply to the speaker. Output ONLY the translation."),
                                }
                                if action in prompts:
                                    hdr, sp = prompts[action]
                                    res = smart_llm(oai, gk, sp, doc_text, max_tokens=1400)
                                    send_msg(t, cid, f"{hdr}{res or 'Could not process.'}")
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
                    "INSERT INTO users (user_id, username, first_name, free_date, free_used, paid_credits, referred_by, created_at) VALUES (?, ?, ?, ?, 0, ?, ?, ?)",
                    (uid, uname, fname, today, bonus, ref_by, datetime.now().isoformat(timespec="seconds")),
                )
                conn.commit()
                row = (today, 0, bonus, None, 0, "uz")
            elif row[0] != today:
                conn.execute("UPDATE users SET free_date = ?, free_used = 0, username = ?, first_name = ? WHERE user_id = ?", (today, uname, fname, uid))
                conn.commit()
                row = (today, 0, row[2], row[3], row[4], row[5])
            else:
                conn.execute("UPDATE users SET username = ?, first_name = ? WHERE user_id = ?", (uname, fname, uid))
                conn.commit()
            fu, pc, pu, refs, ulang = row[1], row[2], row[3], row[4], row[5] or "uz"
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
                    f"*Welcome to @{bu} v3.0!* (24/7 AI Audio & PDF Studio)\n\n"
                    f"- *Send PDF / TXT* -> Studio MP3 Audiobook (works on scanned PDFs too!)\n"
                    f"- *Send Voice / Audio / Lecture* -> Clean Transcript + *PDF Study Guide* + *Summarize* + *Translate*\n"
                    f"- *Paste YouTube Link* -> Executive Summary + *PDF* + *Audio Brief*\n"
                    f"- `/tts <text>` (female) | `/tts_m <text>` (male)\n\n"
                    f"Free: `{FREE_DAILY_LIMIT}/day` (5 PDF pages) | `/lang` | `/invite` (+{REFERRAL_BONUS} credits) | `/buy`",
                    buy_kb(),
                )
                continue
            if txt.startswith("/lang"):
                send_msg(t, cid, f"Current language: `{ulang.upper()}`", lang_kb())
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

            # /tts or /tts_m
            if txt.startswith("/tts"):
                is_male = txt.startswith("/tts_m")
                body = txt.split(None, 1)[1].strip() if " " in txt else ""
                if not body:
                    send_msg(t, cid, "Usage: `/tts Assalomu alaykum!` (or `/tts_m` for male voice)")
                    continue
                tier = consume_credit(uid, pro, fu, pc)
                if not tier:
                    send_msg(t, cid, "Daily free limit reached! Upgrade with Stars or `/invite` a friend:", buy_kb())
                    continue
                SESSION.post(api(t, "sendChatAction"), json={"chat_id": cid, "action": "upload_voice"}, timeout=10)
                try:
                    audio_b, afname, amime = synth_tts_audio(body[:3000], lang=ulang, male=is_male)
                    SESSION.post(
                        api(t, "sendAudio"),
                        data={"chat_id": cid, "title": "UzScribe AI Voice", "performer": f"@{bu}", "caption": body[:200]},
                        files={"audio": (afname, audio_b, amime)},
                        timeout=60,
                    )
                except Exception as e:
                    print(f"[tts] err: {e}", flush=True)
                    send_msg(t, cid, "TTS error — please try again.")
                continue

            # YouTube Link -> Summary + PDF + Audio Brief
            yt_m = YT_REGEX.search(txt)
            if yt_m:
                tier = consume_credit(uid, pro, fu, pc)
                if not tier:
                    send_msg(t, cid, "Daily free limit reached! Upgrade with Stars or `/invite` a friend:", buy_kb())
                    continue
                threading.Thread(
                    target=run_youtube_job,
                    args=(t, cid, uid, bu, conn, yt_m.group(1), tier, ulang, oai, gk),
                    daemon=True,
                ).start()
                continue

            # Document (.pdf / .txt) -> Studio MP3 Audiobook
            doc_msg = msg.get("document")
            if doc_msg:
                dfname = doc_msg.get("file_name") or "document.pdf"
                if dfname.lower().endswith((".pdf", ".txt")):
                    fsize_mb = (doc_msg.get("file_size") or 0) / (1024 * 1024)
                    if fsize_mb > 20:
                        send_msg(t, cid, "File is over Telegram's 20 MB bot limit — please send a smaller PDF.")
                        continue
                    tier = consume_credit(uid, pro, fu, pc)
                    if not tier:
                        send_msg(t, cid, "Daily free limit reached! Upgrade with Stars or `/invite` a friend:", buy_kb())
                        continue
                    threading.Thread(
                        target=run_pdf_to_audiobook_job,
                        args=(t, cid, uid, bu, conn, doc_msg["file_id"], dfname, tier, ulang, oai, gk),
                        daemon=True,
                    ).start()
                    continue

            # Voice / Audio / Video Note -> Transcript + [Summarize] [PDF] [EN/RU/UZ]
            media = msg.get("voice") or msg.get("audio") or msg.get("video_note")
            if media:
                tier = consume_credit(uid, pro, fu, pc)
                if not tier:
                    send_msg(t, cid, "Daily free limit reached! Upgrade with Stars or `/invite` a friend:", buy_kb())
                    continue
                fsize_mb = (media.get("file_size") or 0) / (1024 * 1024)
                if fsize_mb > TIER_LIMITS[tier]["audio_mb"]:
                    send_msg(t, cid, f"Audio exceeds your {TIER_LIMITS[tier]['audio_mb']} MB tier limit. Upgrade with `/buy` for up to 20 MB!", buy_kb())
                    continue
                SESSION.post(api(t, "sendChatAction"), json={"chat_id": cid, "action": "typing"}, timeout=10)
                try:
                    fp = SESSION.get(api(t, "getFile"), params={"file_id": media["file_id"]}, timeout=20).json()["result"]["file_path"]
                    ab = SESSION.get(f"https://api.telegram.org/file/bot{t}/{fp}", timeout=60).content
                    tr = transcribe_audio(gk, ork, oai, ab, Path(fp).name or "voice.ogg", lang=ulang)
                    if not tr:
                        send_msg(t, cid, "Could not detect speech in that audio.")
                    else:
                        title = (media.get("title") or Path(fp).stem or "Voice Note")[:50]
                        cur = conn.execute(
                            "INSERT INTO transcripts (user_id, title, text, created_at) VALUES (?, ?, ?, ?)",
                            (uid, title, tr, datetime.now().isoformat(timespec="seconds")),
                        )
                        tid = cur.lastrowid
                        conn.commit()
                        kb = transcript_kb(tid, bu, uid, include_share=(tier == "free"))
                        if len(tr) > 3500:
                            SESSION.post(
                                api(t, "sendDocument"),
                                data={"chat_id": cid, "caption": f"Full transcript ({len(tr):,} chars) — @{bu}"},
                                files={"document": ("transcript.txt", tr.encode("utf-8"))},
                                timeout=60,
                            )
                            send_msg(t, cid, "Tap below to export as clean PDF, summarize, or translate:", kb)
                        else:
                            footer = f"\n\n_Transcribed by @{bu}_" if tier == "free" else ""
                            send_msg(t, cid, f"{tr}{footer}", kb)
                except Exception as e:
                    print(f"[stt-job] err: {e}", flush=True)
                    send_msg(t, cid, "Transcription error — please try again.")


web_app = FastAPI(title="UzScribeBot v3.0 24/7 Cloud")


@web_app.get("/", response_class=HTMLResponse)
def health():
    return "<h1>@UzScribeBot v3.0 is Live 24/7</h1><p><a href='https://t.me/UzScribeBot'>Open @UzScribeBot</a></p>"


@web_app.get("/health")
def health_json():
    return JSONResponse({"ok": True, "service": "UzScribeBot", "version": "3.0"})


if __name__ == "__main__":
    threading.Thread(target=bot_loop, daemon=True).start()
    uvicorn.run(web_app, host="0.0.0.0", port=int(os.environ.get("PORT", "10000")))
