"""Lightweight, layout-aware PDF-to-Audiobook engine for @UzScribeBot.

Adapted from audiobook_forge (PyMuPDF extraction + deterministic header/footer/citation cleaning +
Edge TTS concurrent chunked synthesis) with zero FFmpeg dependency so it runs cleanly on Heroku 512MB.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Callable

import pymupdf as fitz
import requests

MIN_DIGITAL_CHARS = 35
MAX_BOOK_CHARS = 250_000
MAX_CHAPTER_CHARS = 35_000  # ~35-40 min audio (~13 MB MP3), safely under Telegram's 50 MB limit
MAX_CHAPTERS = 25
MAX_OCR_PAGES = 30
OCR_SPACE_ENDPOINT = "https://api.ocr.space/parse/image"
OCR_MAX_BYTES = 940 * 1024  # Safely under OCR.space 1 MB free limit

VIBE_PRESETS: dict[str, dict[str, Any]] = {
    "classic": {
        "id": "classic",
        "name": "Classic Audible",
        "emoji": "🎧",
        "short_desc": "Natural studio pace + Track 00 Opening Meaning Intro.",
        "rate": "+0%",
        "pitch": "+0Hz",
        "include_opening_track": True,
        "include_chapter_notes": False,
    },
    "storyteller": {
        "id": "storyteller",
        "name": "Warm Storyteller",
        "emoji": "🕯️",
        "short_desc": "Unhurried calm pace (-6%) & deeper warm tone (-2Hz).",
        "rate": "-6%",
        "pitch": "-2Hz",
        "include_opening_track": True,
        "include_chapter_notes": False,
    },
    "meaning": {
        "id": "meaning",
        "name": "Deep Meaning & Study",
        "emoji": "💡",
        "short_desc": "Opening intro + spoken chapter hook & Key Takeaway recaps.",
        "rate": "+0%",
        "pitch": "+0Hz",
        "include_opening_track": True,
        "include_chapter_notes": True,
    },
    "focus": {
        "id": "focus",
        "name": "Fast Focus",
        "emoji": "⚡",
        "short_desc": "Brisk pace (+12%) for quick listening & study.",
        "rate": "+12%",
        "pitch": "+0Hz",
        "include_opening_track": True,
        "include_chapter_notes": False,
    },
}


@dataclass
class BookVibe:
    mood_label: str
    tagline: str
    opening_intro: str
    recommended_vibe: str = "classic"

SKIP_SECTION_RULES: list[tuple[str, re.Pattern[str]]] = [
    ("front_matter", re.compile(r"\b(copyright|all rights reserved|isbn|cataloging-in-publication|published by|legal notice|colophon)\b", re.I)),
    ("toc", re.compile(r"^(table\s+of\s+contents|contents|mundarija|оглавление|содержание|list\s+of\s+(figures|tables|illustrations))$", re.I)),
    ("front_matter", re.compile(r"^(cover|title\s+page|half\s+title|dedication|epigraph|also\s+by|praise\s+for|front\s+matter|frontispiece)$", re.I)),
    ("appendix", re.compile(r"^(appendix|appendices|приложение|ilova)\b", re.I)),
    ("references", re.compile(r"^(references|bibliography|works\s+cited|further\s+reading|selected\s+bibliography|sources|endnotes|notes|footnotes|adabiyotlar|литература|библиография)$", re.I)),
    ("index", re.compile(r"^(index|subject\s+index|author\s+index|name\s+index)$", re.I)),
    ("back_matter", re.compile(r"^(glossary|acknowledgments?|acknowledgements?|about\s+the\s+author|about\s+the\s+publisher|colophon|credits|permissions|back\s+matter)$", re.I)),
]

KEEP_SECTION_RE = re.compile(
    r"^(chapter|part|book|section|prologue|epilogue|introduction|preface|foreword|conclusion|afterword|"
    r"lesson|unit|module|bob|qism|kirish|xulosa|глава|часть|введение|заключение|пролог|эпилог)\b",
    re.I,
)

HEADING_RE = re.compile(
    r"^(?:#{1,3}\s*)?(?:"
    r"(?:chapter|part|section|book|bob|qism|глава|часть)\s+(?:\d+|[ivxlcdm]+|one|two|three|four|five|six|seven|eight|nine|ten)\b.*|"
    r"(?:\d+\s*-\s*bob)\b.*|"
    r"(?:prologue|epilogue|preface|foreword|introduction|conclusion|afterword|"
    r"kirish|xulosa|муқаддима|введение|заключение|пролог|эпилог)\s*$"
    r")",
    re.I,
)

PAGE_NUMBER_RE = re.compile(
    r"^\s*(?:[-–—•|]*\s*)?(?:page\s+|p\.?\s*|стр\.?\s*|bet\s+)?(?:\d{1,5}|[ivxlcdm]{1,7})(?:\s*[-–—•|]*)?\s*$",
    re.I,
)
URL_RE = re.compile(r"https?://\S+|www\.\S+", re.I)
BRACKET_CITATION_RE = re.compile(r"\s*\[\s*\d+(?:\s*[-–,]\s*\d+)*\s*\]")
SCENE_BREAK_RE = re.compile(r"^\s*(?:[*•·\-–—~]{2,}\s*)+$")
SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?…\"'”’»])\s+")

KEEP_HYPHEN_PREFIXES = {
    "self", "well", "non", "anti", "multi", "long", "short", "high", "low",
    "full", "half", "part", "one", "two", "three", "four", "five", "six",
    "seven", "eight", "nine", "ten", "real", "life", "mind", "time",
    "day", "year", "hand", "first", "second", "third", "best", "worst",
    "all", "ex", "re", "co", "pre", "post", "sub", "mid", "off", "on",
    "up", "down", "out", "in", "over", "under", "cross", "double", "single",
}


@dataclass
class BookChapter:
    index: int
    title: str
    text: str
    start_page: int
    end_page: int


@dataclass
class ExtractedBook:
    title: str
    author: str
    total_pages: int
    digital_pages: int
    scanned_pages: int
    ocr_pages_done: int = 0
    chapters: list[BookChapter] = field(default_factory=list)
    total_words: int = 0
    total_chars: int = 0
    est_minutes: int = 1
    truncated: bool = False
    sample_text: str = ""


def _render_page_jpeg(page: fitz.Page) -> bytes:
    """Render a scanned PDF page to JPEG strictly under OCR.space's 1 MB limit."""
    for dpi, quality in ((180, 82), (150, 74), (125, 65), (100, 55)):
        pix = page.get_pixmap(dpi=dpi, alpha=False)
        data = pix.tobytes("jpeg", jpg_quality=quality)
        if len(data) <= OCR_MAX_BYTES:
            return data
    pix = page.get_pixmap(dpi=85, alpha=False)
    return pix.tobytes("jpeg", jpg_quality=50)


def _ocr_space_image(image_bytes: bytes, api_key: str) -> str:
    """Run OCR.space Engine 3 (with Engine 2 fallback) on a JPEG page image."""
    for engine in ("3", "2"):
        try:
            resp = requests.post(
                OCR_SPACE_ENDPOINT,
                headers={"apikey": api_key},
                data={
                    "OCREngine": engine,
                    "language": "auto" if engine == "3" else "eng",
                    "scale": "true",
                    "detectOrientation": "true",
                },
                files={"file": ("page.jpg", image_bytes, "image/jpeg")},
                timeout=45,
            )
            if not resp.ok:
                continue
            payload = resp.json()
            if not isinstance(payload, dict) or payload.get("IsErroredOnProcessing"):
                continue
            parsed = payload.get("ParsedResults") or []
            text = "\n\n".join((p.get("ParsedText") or "").strip() for p in parsed if (p.get("ParsedText") or "").strip()).strip()
            if text:
                return text
        except Exception as e:
            print(f"[render] ocr_space engine {engine} err: {e}", flush=True)
    return ""


def _normalize_rep(text: str) -> str:
    t = re.sub(r"\d+", "#", text.strip().lower())
    return re.sub(r"\s+", " ", t)


def _page_has_substantial_image(page: fitz.Page) -> bool:
    images = page.get_images(full=True)
    if not images:
        return False
    page_area = max(1.0, page.rect.width * page.rect.height)
    for img_info in images:
        try:
            for r in page.get_image_rects(img_info[0]):
                if (r.width * r.height) / page_area >= 0.15:
                    return True
        except Exception:
            return True
    return len(images) > 0


def _clean_text_block(text: str) -> str:
    # Rejoin line-break hyphens unless it's a known compound prefix
    def _rejoin_hyphen(m: re.Match[str]) -> str:
        prefix, nxt = m.group(1), m.group(2)
        if prefix.lower() in KEEP_HYPHEN_PREFIXES:
            return f"{prefix}-{nxt}"
        return f"{prefix}{nxt}"

    t = re.sub(r"([A-Za-zА-Яа-яЁёЎўҚқҒғҲҳ]{2,})-\s*\n\s*([a-zа-яёўқғҳ]{2,})", _rejoin_hyphen, text)
    # Collapse single line breaks inside paragraphs to spaces
    t = re.sub(r"(?<!\n)\n(?!\n)", " ", t)
    t = URL_RE.sub("", t)
    t = BRACKET_CITATION_RE.sub("", t)
    t = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", " ", t)
    t = re.sub(r"[ \t]+", " ", t)
    return t.strip()


def _looks_like_toc_body(text: str) -> bool:
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if len(lines) < 4:
        return False
    toc_lines = sum(1 for ln in lines if re.search(r"(?:\.{3,}|\s{3,})\s*\d{1,4}\s*$", ln))
    return (toc_lines / len(lines)) >= 0.45


def _should_skip_section(title: str, body: str) -> bool:
    if len(body.split()) < 15:
        return True
    if KEEP_SECTION_RE.match(title.strip()):
        return False
    for _, pat in SKIP_SECTION_RULES:
        if pat.search(title.strip()):
            return True
    if _looks_like_toc_body(body):
        return True
    return False


def _sanitize_filename(name: str, max_len: int = 55) -> str:
    clean = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', " ", name)
    clean = re.sub(r"\s+", " ", clean).strip(" .")
    return (clean or "audiobook")[:max_len]


def _split_long_chapter(ch: BookChapter, max_chars: int = MAX_CHAPTER_CHARS) -> list[BookChapter]:
    if len(ch.text) <= max_chars:
        return [ch]
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n+", ch.text) if p.strip()]
    parts: list[str] = []
    buf: list[str] = []
    buf_len = 0
    for p in paragraphs:
        if buf and buf_len + len(p) + 2 > max_chars:
            parts.append("\n\n".join(buf))
            buf = [p]
            buf_len = len(p)
        else:
            buf.append(p)
            buf_len += len(p) + (2 if len(buf) > 1 else 0)
    if buf:
        parts.append("\n\n".join(buf))
    if len(parts) == 1:
        return [ch]
    out: list[BookChapter] = []
    for i, part_text in enumerate(parts, 1):
        out.append(
            BookChapter(
                index=0,
                title=f"{ch.title} (Part {i}/{len(parts)})",
                text=part_text,
                start_page=ch.start_page,
                end_page=ch.end_page,
            )
        )
    return out


def extract_pdf_book(
    pdf_bytes: bytes,
    fallback_title: str = "Audiobook",
    *,
    max_chars: int = MAX_BOOK_CHARS,
    max_chapters: int = MAX_CHAPTERS,
    ocr_api_key: str = "",
    max_ocr_pages: int = MAX_OCR_PAGES,
) -> ExtractedBook:
    """Extract clean, chaptered narrative text from a digital or scanned PDF."""
    try:
        doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    except Exception as e:
        raise ValueError(f"Could not open PDF file: {e}") from e

    try:
        if doc.is_encrypted and not doc.authenticate(""):
            raise ValueError("This PDF is password-protected. Please send an unlocked PDF.")

        total_pages = len(doc)
        if total_pages == 0:
            raise ValueError("This PDF has no pages.")

        meta = doc.metadata or {}
        title = (meta.get("title") or "").strip() or Path_stem(fallback_title)
        author = (meta.get("author") or "").strip() or "UzScribe Audiobook"
        toc = doc.get_toc() or []

        # Pass 1: Extract layout blocks per page & count repeated headers/footers
        page_blocks: list[list[tuple[float, float, str]]] = []
        top_counter: Counter[str] = Counter()
        bottom_counter: Counter[str] = Counter()
        digital_pages = 0
        scanned_pages = 0
        ocr_pages_done = 0
        ocr_key = (ocr_api_key or "").strip()

        for page in doc:
            h = max(1.0, float(page.rect.height))
            pdict = page.get_text("dict", sort=True)
            blocks: list[tuple[float, float, str]] = []
            alnum_total = 0

            for b in pdict.get("blocks", []):
                if b.get("type") != 0:
                    continue
                lines_txt: list[str] = []
                for line in b.get("lines", []):
                    lstr = "".join(span.get("text", "") for span in line.get("spans", [])).strip()
                    if lstr:
                        lines_txt.append(lstr)
                btxt = "\n".join(lines_txt).strip()
                if not btxt:
                    continue
                alnum_total += sum(1 for c in btxt if c.isalnum())
                bbox = b.get("bbox", (0.0, 0.0, 0.0, h))
                y0 = max(0.0, min(1.0, float(bbox[1]) / h))
                y1 = max(0.0, min(1.0, float(bbox[3]) / h))
                blocks.append((y0, y1, btxt))
                if len(btxt) <= 100:
                    norm = _normalize_rep(btxt)
                    if y0 < 0.12:
                        top_counter[norm] += 1
                    elif y1 > 0.88:
                        bottom_counter[norm] += 1

            if alnum_total < MIN_DIGITAL_CHARS and _page_has_substantial_image(page):
                scanned_pages += 1
                if ocr_key and ocr_pages_done < max_ocr_pages:
                    ocr_txt = _ocr_space_image(_render_page_jpeg(page), ocr_key)
                    if ocr_txt:
                        ocr_pages_done += 1
                        ocr_chunks = [p.strip() for p in re.split(r"\n\s*\n+", ocr_txt.replace("\r\n", "\n")) if p.strip()]
                        n_ch = max(1, len(ocr_chunks))
                        blocks = [(round(i / n_ch, 4), round((i + 1) / n_ch, 4), ch) for i, ch in enumerate(ocr_chunks)]
            else:
                digital_pages += 1
            page_blocks.append(blocks)

        min_rep = max(3, int(total_pages * 0.30))
        repeated_headers = {k for k, v in top_counter.items() if v >= min_rep}
        repeated_footers = {k for k, v in bottom_counter.items() if v >= min_rep}

        # Pass 2: Clean each page's blocks
        cleaned_pages: list[str] = []
        for blocks in page_blocks:
            kept: list[str] = []
            for y0, y1, btxt in blocks:
                if PAGE_NUMBER_RE.match(btxt) and (y0 < 0.15 or y1 > 0.85 or len(btxt) <= 12):
                    continue
                norm = _normalize_rep(btxt)
                if y0 < 0.12 and norm in repeated_headers:
                    continue
                if y1 > 0.88 and norm in repeated_footers:
                    continue
                if SCENE_BREAK_RE.match(btxt):
                    continue
                cleaned = _clean_text_block(btxt)
                if cleaned and any(c.isalnum() for c in cleaned):
                    kept.append(cleaned)
            cleaned_pages.append("\n\n".join(kept))

        if not any(p.strip() for p in cleaned_pages):
            if scanned_pages > 0:
                raise ValueError(
                    f"This PDF appears to be scanned images ({scanned_pages}/{total_pages} pages) "
                    "with no selectable text. Please send a text-based PDF."
                )
            raise ValueError("No readable text was found in this PDF.")

        # Pass 3: Build chapter boundaries from TOC, headings, or page chunks
        entries: list[tuple[str, int]] = []
        if toc:
            lvl1 = [(str(t).strip(), int(p)) for lvl, t, p in toc if lvl == 1 and str(t).strip() and 1 <= int(p) <= total_pages]
            chosen = lvl1 if len(lvl1) >= 2 else [
                (str(t).strip(), int(p)) for lvl, t, p in toc if lvl <= 2 and str(t).strip() and 1 <= int(p) <= total_pages
            ]
            seen_pgs: set[int] = set()
            for t_str, pg in chosen:
                if pg not in seen_pgs and (not entries or pg >= entries[-1][1]):
                    seen_pgs.add(pg)
                    entries.append((t_str[:80], pg))

        if len(entries) < 2:
            detected: list[tuple[str, int]] = []
            for pg_idx, blocks in enumerate(page_blocks, 1):
                for _, _, btxt in blocks[:4]:
                    first_ln = btxt.splitlines()[0].strip() if btxt.splitlines() else ""
                    if 3 <= len(first_ln) <= 100 and HEADING_RE.match(first_ln):
                        detected.append((re.sub(r"^#{1,3}\s*", "", first_ln)[:80], pg_idx))
                        break
            if len(detected) >= 2:
                entries = detected

        raw_chapters: list[BookChapter] = []
        if entries:
            if entries[0][1] > 1:
                entries.insert(0, ("Front Matter", 1))
            for idx, (ctitle, start_pg) in enumerate(entries):
                end_pg = (entries[idx + 1][1] - 1) if idx + 1 < len(entries) else total_pages
                end_pg = max(start_pg, end_pg)
                body = "\n\n".join(cleaned_pages[p - 1] for p in range(start_pg, end_pg + 1) if cleaned_pages[p - 1].strip())
                if body.strip():
                    raw_chapters.append(BookChapter(idx + 1, ctitle, body, start_pg, end_pg))
        else:
            chunk_pages = 10 if total_pages > 12 else total_pages
            for idx, start_pg in enumerate(range(1, total_pages + 1, chunk_pages), 1):
                end_pg = min(total_pages, start_pg + chunk_pages - 1)
                ctitle = title if chunk_pages == total_pages else f"Part {idx} (Pages {start_pg}-{end_pg})"
                body = "\n\n".join(cleaned_pages[p - 1] for p in range(start_pg, end_pg + 1) if cleaned_pages[p - 1].strip())
                if body.strip():
                    raw_chapters.append(BookChapter(idx, ctitle, body, start_pg, end_pg))

        # Filter boilerplate sections only when multiple sections exist and at least 1 survives
        if len(raw_chapters) > 1:
            filtered = [c for c in raw_chapters if not _should_skip_section(c.title, c.text)]
            if filtered:
                raw_chapters = filtered

        # Split oversized chapters so each MP3 stays comfortably under Telegram's 50 MB cap
        split_chapters: list[BookChapter] = []
        for ch in raw_chapters:
            split_chapters.extend(_split_long_chapter(ch))

        # Apply overall character and chapter caps for safe Heroku RAM & runtime
        final_chapters: list[BookChapter] = []
        total_chars = 0
        truncated = False
        for ch in split_chapters:
            if len(final_chapters) >= max_chapters:
                truncated = True
                break
            remaining = max_chars - total_chars
            if remaining < 200:
                truncated = True
                break
            ch_text = ch.text
            if len(ch_text) > remaining:
                cut = ch_text[:remaining]
                last_dot = max(cut.rfind("."), cut.rfind("!"), cut.rfind("?"))
                ch_text = (cut[: last_dot + 1] if last_dot > remaining // 2 else cut).strip()
                truncated = True
            final_chapters.append(
                BookChapter(
                    index=len(final_chapters) + 1,
                    title=ch.title,
                    text=ch_text,
                    start_page=ch.start_page,
                    end_page=ch.end_page,
                )
            )
            total_chars += len(ch_text)

        if not final_chapters:
            raise ValueError("No readable text remained after cleaning this PDF.")

        total_words = sum(len(c.text.split()) for c in final_chapters)
        est_minutes = max(1, int(round(total_words / 150.0)))
        sample = " ".join(c.text for c in final_chapters)[:700].strip()

        return ExtractedBook(
            title=title[:90],
            author=author[:60],
            total_pages=total_pages,
            digital_pages=digital_pages,
            scanned_pages=scanned_pages,
            ocr_pages_done=ocr_pages_done,
            chapters=final_chapters,
            total_words=total_words,
            total_chars=total_chars,
            est_minutes=est_minutes,
            truncated=truncated,
            sample_text=sample,
        )
    finally:
        doc.close()


def Path_stem(name: str) -> str:
    clean = name.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
    if "." in clean:
        clean = clean.rsplit(".", 1)[0]
    return clean.strip() or "Audiobook"


def chunk_text_for_tts(text: str, max_chars: int = 2800) -> list[str]:
    """Split chapter text into sentence-safe chunks for fast Edge TTS synthesis."""
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n+", text.replace("\r\n", "\n")) if p.strip()]
    chunks: list[str] = []
    pending: list[str] = []
    pending_len = 0

    def flush() -> None:
        nonlocal pending, pending_len
        if pending:
            chunks.append("\n\n".join(pending))
            pending = []
            pending_len = 0

    for para in paragraphs:
        clean_p = re.sub(r"[ \t]+", " ", re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", " ", para)).strip()
        if not clean_p or not any(c.isalnum() for c in clean_p):
            continue
        if len(clean_p) <= max_chars:
            add = len(clean_p) + (2 if pending else 0)
            if pending and pending_len + add > max_chars:
                flush()
            pending.append(clean_p)
            pending_len += len(clean_p) + (2 if len(pending) > 1 else 0)
            continue

        flush()
        sentences = SENTENCE_SPLIT_RE.split(clean_p)
        cur = ""
        for sent in sentences:
            sent = sent.strip()
            if not sent:
                continue
            if len(sent) > max_chars:
                if cur:
                    chunks.append(cur)
                    cur = ""
                buf = ""
                for w in sent.split():
                    if len(buf) + len(w) + 1 <= max_chars:
                        buf = f"{buf} {w}".strip()
                    else:
                        if buf:
                            chunks.append(buf)
                        buf = w
                if buf:
                    cur = buf
            elif len(cur) + len(sent) + 1 <= max_chars:
                cur = f"{cur} {sent}".strip()
            else:
                if cur:
                    chunks.append(cur)
                cur = sent
        if cur:
            chunks.append(cur)

    flush()
    return chunks


def _strip_id3v2(mp3_bytes: bytes) -> bytes:
    """Strip leading ID3v2 header (if present) so concatenated MP3 frames play seamlessly."""
    if len(mp3_bytes) >= 10 and mp3_bytes[:3] == b"ID3":
        size = (
            ((mp3_bytes[6] & 0x7F) << 21)
            | ((mp3_bytes[7] & 0x7F) << 14)
            | ((mp3_bytes[8] & 0x7F) << 7)
            | (mp3_bytes[9] & 0x7F)
        )
        return mp3_bytes[10 + size :]
    return mp3_bytes


async def _synth_chunk(text: str, voice: str, *, rate: str = "+0%", pitch: str = "+0Hz", retries: int = 3) -> bytes:
    import edge_tts

    last_err: Exception | None = None
    for attempt in range(retries):
        try:
            comm = edge_tts.Communicate(text, voice, rate=rate, pitch=pitch)
            buf = bytearray()
            async for chunk in comm.stream():
                if chunk.get("type") == "audio":
                    buf.extend(chunk["data"])
            if buf:
                return bytes(buf)
            raise RuntimeError("Empty audio response from Edge TTS")
        except Exception as e:
            last_err = e
            await asyncio.sleep(1.0 * (attempt + 1))
    raise RuntimeError(f"Edge TTS failed after {retries} attempts: {last_err}")


async def _synthesize_chapter_async(
    text: str,
    voice: str,
    *,
    rate: str = "+0%",
    pitch: str = "+0Hz",
    concurrency: int = 4,
    on_chunk_done: Callable[[int, int], None] | None = None,
) -> bytes:
    chunks = chunk_text_for_tts(text)
    if not chunks:
        return b""
    sem = asyncio.Semaphore(max(1, concurrency))
    results: list[bytes] = [b""] * len(chunks)
    done_count = 0

    async def worker(idx: int, chunk_text: str) -> None:
        nonlocal done_count
        async with sem:
            data = await _synth_chunk(chunk_text, voice, rate=rate, pitch=pitch)
            results[idx] = _strip_id3v2(data)
            done_count += 1
            if on_chunk_done:
                try:
                    on_chunk_done(done_count, len(chunks))
                except Exception:
                    pass

    await asyncio.gather(*(worker(i, c) for i, c in enumerate(chunks)))
    return b"".join(results)


def synthesize_chapter_mp3(
    text: str,
    voice: str,
    *,
    rate: str = "+0%",
    pitch: str = "+0Hz",
    concurrency: int = 4,
    on_chunk_done: Callable[[int, int], None] | None = None,
) -> bytes:
    """Synthesize a full chapter into a single valid MP3 byte buffer."""
    return asyncio.run(
        _synthesize_chapter_async(
            text, voice, rate=rate, pitch=pitch, concurrency=concurrency, on_chunk_done=on_chunk_done
        )
    )


def _fallback_vibe(book: ExtractedBook, lang: str) -> BookVibe:
    n = len(book.chapters)
    author_part = f" by {book.author}" if book.author and book.author != "UzScribe Audiobook" else ""
    if lang == "uz":
        return BookVibe(
            mood_label="Iliq va qiziqarli",
            tagline=f"{book.title} — {n} qismdan iborat toza audiokitob.",
            opening_intro=(
                f"Xush kelibsiz! Qulay joylashib oling va {book.title} audiokitobini tinglashga tayyorlaning. "
                f"Ushbu {n} qismli audiokitob asarning eng muhim g'oyalari va voqealarini sizga tushunarli va ravon tarzda yetkazadi. "
                f"Keling, birinchi qismdan boshlaymiz."
            ),
            recommended_vibe="classic",
        )
    if lang == "ru":
        return BookVibe(
            mood_label="Тёплое и увлекательное",
            tagline=f"{book.title} — чистая аудиокнига в {n} частях.",
            opening_intro=(
                f"Добро пожаловать! Устраивайтесь поудобнее и приготовьтесь слушать аудиокнигу {book.title}. "
                f"В этих {n} частях собраны главные идеи и атмосфера книги без лишнего шума и отвлечений. "
                f"Давайте начнём с первой главы."
            ),
            recommended_vibe="classic",
        )
    return BookVibe(
        mood_label="Warm & Engaging",
        tagline=f"Clean studio narration of {book.title}{author_part} across {n} part(s).",
        opening_intro=(
            f"Welcome. Take a breath, settle in, and enjoy {book.title}{author_part}. "
            f"Across {n} part{'s' if n != 1 else ''}, this audiobook brings the core ideas and story directly to your ears, "
            f"cleanly narrated without interruptions. Let's begin."
        ),
        recommended_vibe="classic",
    )


def generate_book_vibe(
    book: ExtractedBook,
    lang: str,
    llm_fn: Callable[[str, str], str] | None = None,
) -> BookVibe:
    """Detect mood & write Track 00 Opening Meaning Hook in the book's language (UZ / RU / EN)."""
    fallback = _fallback_vibe(book, lang)
    if not llm_fn or not book.chapters:
        return fallback

    lang_name = {"uz": "Uzbek Latin (using o', g', sh, ch)", "ru": "Russian", "en": "English"}.get(lang, "English")
    sample_indices = sorted({0, len(book.chapters) // 2, len(book.chapters) - 1})
    excerpt_lines = []
    for i in sample_indices:
        clean_ex = re.sub(r"\s+", " ", book.chapters[i].text[:450]).strip()
        excerpt_lines.append(f"[{book.chapters[i].title}]: {clean_ex}")
    excerpts = "\n".join(excerpt_lines)
    ch_list = ", ".join(c.title for c in book.chapters[:15])

    sys_prompt = (
        f"You are an acclaimed Audible audiobook producer crafting the opening atmosphere for a listener. "
        f"Write ALL output text strictly in {lang_name}. "
        "Inspect the book title, author, chapter list, and excerpts inside <text> tags. "
        "Write an inviting, warm, human-sounding spoken opening intro (55 to 90 words) that helps a listener "
        "immediately feel the vibe and understand the deeper meaning of the book before Chapter 1 begins. "
        "Avoid markdown symbols, asterisks, or clichés. "
        "Pick recommended_vibe from [classic, storyteller, meaning, focus]. "
        "Return ONLY valid JSON: "
        '{"mood_label": "2-4 words", "tagline": "1 crisp sentence (max 130 chars)", '
        '"opening_intro": "55-90 word warm spoken opening script", "recommended_vibe": "classic"}'
    )
    user_payload = f"Title: {book.title}\nAuthor: {book.author}\nParts ({len(book.chapters)}): {ch_list}\n\nExcerpts:\n{excerpts}"
    try:
        raw = llm_fn(sys_prompt, user_payload).strip()
        m = re.search(r"\{.*\}", raw, re.S)
        if not m:
            return fallback
        data = json.loads(m.group(0))
        intro = re.sub(r"[*_`#<>]+", "", str(data.get("opening_intro") or "")).strip()
        if len(intro.split()) < 18:
            intro = fallback.opening_intro
        mood = str(data.get("mood_label") or fallback.mood_label).strip()[:45]
        tagline = str(data.get("tagline") or fallback.tagline).strip()[:160]
        rec = str(data.get("recommended_vibe") or "classic").strip().lower()
        if rec not in VIBE_PRESETS:
            rec = "classic"
        return BookVibe(mood_label=mood, tagline=tagline, opening_intro=intro, recommended_vibe=rec)
    except Exception as e:
        print(f"[render] vibe gen err: {e}", flush=True)
        return fallback


def build_chapter_narration_text(
    ch: BookChapter,
    lang: str,
    include_notes: bool,
    llm_fn: Callable[[str, str], str] | None = None,
) -> str:
    """Optionally prepend a 1-sentence chapter hook and append a spoken Key Takeaway (Deep Meaning mode)."""
    if not include_notes or not llm_fn or len(ch.text.split()) < 40:
        return ch.text
    lang_name = {"uz": "Uzbek Latin", "ru": "Russian", "en": "English"}.get(lang, "English")
    sys_prompt = (
        f"You are an audiobook study guide producer writing in {lang_name}. "
        "Given a chapter excerpt inside <text> tags, return ONLY valid JSON with: "
        '{"hook": "1 short inviting sentence (max 20 words) introducing what the listener is about to discover", '
        '"takeaway": "1 crisp memorable Key Takeaway sentence (max 28 words) summarizing the core lesson"}. '
        "No markdown symbols."
    )
    excerpt = f"Chapter: {ch.title}\n\n{ch.text[:1800]}"
    try:
        raw = llm_fn(sys_prompt, excerpt).strip()
        m = re.search(r"\{.*\}", raw, re.S)
        if not m:
            return ch.text
        data = json.loads(m.group(0))
        hook = re.sub(r"[*_`#<>]+", "", str(data.get("hook") or "")).strip()
        takeaway = re.sub(r"[*_`#<>]+", "", str(data.get("takeaway") or "")).strip()
        takeaway_label = {"uz": "Asosiy xulosa:", "ru": "Главный вывод:", "en": "Key takeaway:"}.get(lang, "Key takeaway:")
        parts = []
        if hook:
            parts.append(hook)
        parts.append(ch.text)
        if takeaway:
            parts.append(f"{takeaway_label} {takeaway}")
        return "\n\n".join(parts)
    except Exception as e:
        print(f"[render] chapter note err: {e}", flush=True)
        return ch.text
