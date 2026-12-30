#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
CryptoGraph Global
Crypto RSS -> Persian + English -> Telegram channel
Python 3.10+ | Standard library only
"""

from __future__ import annotations

import argparse
import html
import json
import logging
import os
import re
import signal
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path

try:
    from zoneinfo import ZoneInfo
    TEHRAN_TZ: tzinfo = ZoneInfo("Asia/Tehran")
except Exception:
    TEHRAN_TZ = timezone(timedelta(hours=3, minutes=30))

log = logging.getLogger("cryptograph")

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

CHANNEL_HANDLE = os.environ.get("TELEGRAM_CHANNEL_HANDLE", "CryptoGraphMedia").strip().lstrip("@")
CHANNEL_URL = f"https://t.me/{CHANNEL_HANDLE}"

TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHANNEL_ID = os.environ.get("TELEGRAM_CHANNEL_ID", "").strip()
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()

SOURCES = [
    ("Cointelegraph", "https://cointelegraph.com/rss"),
    ("Decrypt", "https://decrypt.co/feed"),
    ("BeInCrypto", "https://beincrypto.com/feed/"),
    ("The Block", "https://www.theblock.co/rss.xml"),
]

BASE_DIR = Path(__file__).resolve().parent
SEEN_FILE = BASE_DIR / "seen.json"
TITLES_FILE = BASE_DIR / "seen_titles.json"
DAILY_FILE = BASE_DIR / "daily.json"

DIGEST_HOUR = int(os.environ.get("DIGEST_HOUR", "21"))
DAILY_MAX = int(os.environ.get("DAILY_MAX", "15"))
MAX_PER_RUN = int(os.environ.get("MAX_PER_RUN", "2"))
POST_DELAY = int(os.environ.get("POST_DELAY", "90"))
DEFAULT_INTERVAL = int(os.environ.get("BOT_INTERVAL", "10"))

TEXT_LIMIT = 4000
PHOTO_CAPTION_LIMIT = 950
FA_DIGITS_TABLE = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")
BIDI_RE = re.compile(r"[\u200e\u200f\u202a-\u202e\u2066-\u2069]")
RLM = "\u200f"
LRI = "\u2066"
PDI = "\u2069"
CONTENT_NS = "{http://purl.org/rss/1.0/modules/content/}"
MEDIA_NS = "{http://search.yahoo.com/mrss/}"
STOPWORDS = {
    "the", "a", "an", "of", "to", "in", "for", "on", "and", "or", "is",
    "are", "as", "at", "by", "with", "from", "after", "amid", "over",
    "its", "it", "this", "that", "says", "say", "new", "will", "has",
    "have", "be", "not", "but", "into", "about", "how", "why",
}

HIGH_WORDS = {
    "sec", "etf", "etfs", "hack", "hacks", "hacked", "exploit", "stolen",
    "theft", "lawsuit", "court", "judge", "regulator", "regulation", "ban",
    "banned", "bankruptcy", "bankrupt", "crash", "plunge", "collapse",
    "halving", "blackrock", "coinbase", "binance", "tether", "sanctions",
    "war", "trump", "iran", "fed", "fomc", "record", "billion", "approval",
    "approved", "reserve", "treasury", "fraud", "arrested", "shutdown",
    "emergency", "default", "security", "attack", "hackers",
}
MID_WORDS = {
    "bitcoin", "ethereum", "solana", "xrp", "rally", "surge", "million",
    "whale", "whales", "liquidation", "stablecoin", "institutional",
    "partnership", "acquisition", "launch", "airdrop", "upgrade",
    "inflows", "outflows", "mining", "crypto", "cryptocurrency",
}

_STOP = False


# ---------------------------------------------------------------------------
# Time, files, and HTTP
# ---------------------------------------------------------------------------

def now_tehran() -> datetime:
    return datetime.now(tz=TEHRAN_TZ)


def today_str() -> str:
    return now_tehran().strftime("%Y-%m-%d")


def digest_due() -> bool:
    return now_tehran().hour >= DIGEST_HOUR


def atomic_write_json(path: Path, data) -> None:
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def load_json(path: Path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default
    except Exception as exc:
        log.warning("Could not read %s: %s", path.name, exc)
        return default


def http_get(
    url: str,
    params: dict | None = None,
    timeout: int = 25,
    retries: int = 3,
    backoff: float = 2.0,
) -> bytes:
    if params:
        separator = "&" if "?" in url else "?"
        url += separator + urllib.parse.urlencode(params)

    request = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0 CryptoGraphGlobal/1.0"},
    )
    last_error: Exception | None = None

    for attempt in range(retries):
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.read()
        except urllib.error.HTTPError as exc:
            if 400 <= exc.code < 500 and exc.code != 429:
                raise RuntimeError(f"HTTP {exc.code}: {url}") from exc
            last_error = exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_error = exc

        if attempt + 1 < retries:
            time.sleep(backoff * (attempt + 1))

    if last_error:
        raise last_error
    raise RuntimeError(f"Request failed: {url}")


def http_post_json(url: str, payload: dict, timeout: int = 30) -> dict:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        headers={
            "User-Agent": "Mozilla/5.0 CryptoGraphGlobal/1.0",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8", "replace"))


# ---------------------------------------------------------------------------
# Telegram
# ---------------------------------------------------------------------------

def telegram_call(method: str, payload: dict, retries: int = 4) -> dict:
    if not TELEGRAM_BOT_TOKEN:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is not configured")

    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/{method}"
    encoded = urllib.parse.urlencode(payload).encode()
    request = urllib.request.Request(
        url,
        data=encoded,
        headers={
            "User-Agent": "Mozilla/5.0 CryptoGraphGlobal/1.0",
            "Content-Type": "application/x-www-form-urlencoded",
        },
    )

    last_error: Exception | None = None
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                result = json.loads(response.read().decode("utf-8", "replace"))

            if result.get("ok"):
                return result

            if result.get("error_code") == 429:
                wait = int(result.get("parameters", {}).get("retry_after", 5)) + 1
                log.warning("Telegram rate limit; waiting %s seconds", wait)
                time.sleep(wait)
                continue

            raise RuntimeError(
                f"Telegram error {result.get('error_code')}: "
                f"{result.get('description', 'unknown error')}"
            )

        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "replace")
            if exc.code == 429:
                try:
                    result = json.loads(body)
                    wait = int(result.get("parameters", {}).get("retry_after", 5)) + 1
                    time.sleep(wait)
                    continue
                except Exception:
                    pass
            if 400 <= exc.code < 500:
                raise RuntimeError(f"Telegram HTTP {exc.code}: {body[:300]}") from exc
            last_error = exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_error = exc

        if attempt + 1 < retries:
            time.sleep(2 * (attempt + 1))

    if last_error:
        raise last_error
    raise RuntimeError("Telegram request failed after retries")


def send_telegram(text: str) -> None:
    if not TELEGRAM_CHANNEL_ID:
        raise RuntimeError("TELEGRAM_CHANNEL_ID is not configured")
    telegram_call("sendMessage", {
        "chat_id": TELEGRAM_CHANNEL_ID,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": "true",
    })


def send_telegram_photo(photo: str, caption: str) -> None:
    if not TELEGRAM_CHANNEL_ID:
        raise RuntimeError("TELEGRAM_CHANNEL_ID is not configured")
    telegram_call("sendPhoto", {
        "chat_id": TELEGRAM_CHANNEL_ID,
        "photo": photo,
        "caption": caption,
        "parse_mode": "HTML",
    })


# ---------------------------------------------------------------------------
# Persistent state
# ---------------------------------------------------------------------------

def load_seen() -> dict[str, float]:
    data = load_json(SEEN_FILE, {})
    if isinstance(data, dict):
        cleaned = {}
        for key, value in data.items():
            try:
                cleaned[str(key)] = float(value)
            except (TypeError, ValueError):
                continue
        return cleaned
    if isinstance(data, list):
        stamp = time.time()
        return {str(value): stamp for value in data}
    return {}


def save_seen(seen: dict[str, float]) -> None:
    if len(seen) > 5000:
        seen = dict(sorted(seen.items(), key=lambda pair: pair[1])[-5000:])
    atomic_write_json(SEEN_FILE, seen)


def load_titles() -> list[str]:
    data = load_json(TITLES_FILE, [])
    return [str(item) for item in data] if isinstance(data, list) else []


def save_titles(titles: list[str]) -> None:
    atomic_write_json(TITLES_FILE, titles[-500:])


def load_daily() -> dict:
    data = load_json(DAILY_FILE, {})
    return data if isinstance(data, dict) else {}


def save_daily(data: dict) -> None:
    atomic_write_json(DAILY_FILE, data)


# ---------------------------------------------------------------------------
# Text cleanup and Persian formatting
# ---------------------------------------------------------------------------

def clean(text: str | None) -> str:
    text = re.sub(r"<[^>]+>", " ", text or "")
    text = html.unescape(text)
    return " ".join(text.split())


def fa_digits(text: str) -> str:
    return (text or "").translate(FA_DIGITS_TABLE)


PERSIAN_RULES = [
    (r"بیت\s+کوین", "بیت‌کوین"),
    (r"لایت\s+کوین", "لایت‌کوین"),
    (r"بلک\s+راک", "بلک‌راک"),
    (r"وال\s+استریت", "وال‌استریت"),
    (r"سرمایه\s+گذار", "سرمایه‌گذار"),
    (r"سرمایه\s+گذاری", "سرمایه‌گذاری"),
    (r"رمز\s+نگاری", "رمزنگاری"),
    (r"راه\s+اندازی", "راه‌اندازی"),
    (r"نقطه‌ای\s+ETF", "ETF اسپات"),
    (r"ETF\s+نقطه‌ای", "ETF اسپات"),
    (r"بیت‌کوین\s+نقطه‌ای", "بیت‌کوین اسپات"),
    (r"افزایش\s+نرخ(?!\s+بهره)", "افزایش نرخ بهره"),
    (r"کاهش\s+نرخ(?!\s+بهره)", "کاهش نرخ بهره"),
    (r"رالی", "روند صعودی"),
]


def normalize_persian(text: str | None) -> str:
    text = (text or "").replace("ي", "ی").replace("ك", "ک")
    for pattern, replacement in PERSIAN_RULES:
        text = re.sub(pattern, replacement, text)
    text = re.sub(r"(?<![\u0600-\u06FF])(ن?می)\s+([\u0600-\u06FF])", r"\1‌\2", text)
    text = re.sub(r"([\u0600-\u06FF])\s+(هایی|های|ها)(?![\u0600-\u06FF])", r"\1‌\2", text)
    text = text.replace("...", "…")
    text = text.replace(",", "،").replace(";", "؛").replace("?", "؟")
    text = re.sub(r"\s+([،؛؟!…:.])", r"\1", text)
    text = re.sub(r"([،؛؟!])(?=[\u0600-\u06FF])", r"\1 ", text)
    text = re.sub(r"[ \t]{2,}", " ", text)
    return text.strip()


LATIN_PHRASE_RE = re.compile(
    r"(?<![A-Za-z0-9])"
    r"(?:[\$€£]\d[\d.,]*|[A-Za-z][A-Za-z0-9.&+%'\-/]*)"
    r"(?:[ \t]+(?:[\$€£]\d[\d.,]*|[A-Za-z][A-Za-z0-9.&+%'\-/]*))*"
)


def fix_mixed_rtl(text: str | None) -> str:
    text = BIDI_RE.sub("", text or "")

    def isolate(match: re.Match) -> str:
        return f"{LRI}{match.group(0)}{PDI}"

    lines = []
    for line in text.split("\n"):
        line = LATIN_PHRASE_RE.sub(isolate, line)
        lines.append(RLM + line if line.strip() else line)
    return "\n".join(lines)


def trim_text(text: str | None, limit: int) -> str:
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    if limit <= 5:
        return ""
    shortened = text[:limit - 1].rstrip()
    if " " in shortened:
        shortened = shortened.rsplit(" ", 1)[0]
    return shortened.rstrip(" ,.;:،؛") + "…"


# ---------------------------------------------------------------------------
# Translation
# ---------------------------------------------------------------------------

def google_translate(text: str, target: str = "fa") -> str:
    body = http_get(
        "https://translate.googleapis.com/translate_a/single",
        {
            "client": "gtx",
            "sl": "en",
            "tl": target,
            "dt": "t",
            "q": text,
        },
        timeout=25,
        retries=2,
    )
    data = json.loads(body.decode("utf-8"))
    return "".join(
        part[0] for part in data[0] if part and part[0]
    ).strip()


def mymemory_translate(text: str, target: str = "fa") -> str:
    output = []
    for line in text.splitlines():
        if not line.strip():
            output.append("")
            continue

        chunks = []
        remaining = line.strip()
        while remaining:
            cut = min(450, len(remaining))
            if len(remaining) > cut:
                space = remaining.rfind(" ", 0, cut)
                if space > 200:
                    cut = space
            chunk = remaining[:cut]
            remaining = remaining[cut:].strip()

            body = http_get(
                "https://api.mymemory.translated.net/get",
                {"q": chunk, "langpair": f"en|{target}"},
                timeout=25,
                retries=2,
            )
            data = json.loads(body.decode("utf-8"))
            translated = (data.get("responseData") or {}).get("translatedText", "")
            chunks.append(html.unescape(translated).strip())
            time.sleep(1)

        output.append(" ".join(chunks))
    return "\n".join(output).strip()


def translate(text: str, target: str = "fa") -> str:
    text = (text or "").strip()
    if not text:
        return ""

    for name, function in (
        ("Google", google_translate),
        ("MyMemory", mymemory_translate),
    ):
        try:
            result = function(text, target)
            if result:
                return result
        except Exception as exc:
            log.warning("%s translation failed: %s", name, exc)

    raise RuntimeError("All translation services failed")


def translate_with_gemini(en_title: str, en_desc: str) -> tuple[str, str] | None:
    if not GEMINI_API_KEY:
        return None

    prompt = (
        "You are a professional Persian crypto-news editor. Translate the English "
        "crypto news into fluent, accurate, neutral Persian. Do not invent facts, "
        "numbers, quotes or claims. Keep crypto names and tickers accurate. "
        "Return only JSON with keys title and summary.\n\n"
        f"English title: {en_title}\n\n"
        f"English summary: {en_desc[:900]}"
    )

    # Use a currently configurable model; fallback models are attempted in order.
    models = [
        os.environ.get("GEMINI_MODEL", "gemini-2.5-flash"),
        "gemini-2.0-flash",
    ]

    for model in dict.fromkeys(models):
        try:
            url = (
                "https://generativelanguage.googleapis.com/v1beta/models/"
                f"{model}:generateContent?key={urllib.parse.quote(GEMINI_API_KEY)}"
            )
            payload = {
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {
                    "responseMimeType": "application/json",
                    "temperature": 0.25,
                },
            }
            data = http_post_json(url, payload, timeout=35)
            candidates = data.get("candidates") or []
            if not candidates:
                continue
            parts = candidates[0].get("content", {}).get("parts", [])
            if not parts:
                continue
            result = json.loads(parts[0].get("text", "{}"))
            title = str(result.get("title") or "").strip()
            summary = str(result.get("summary") or "").strip()
            if title:
                return title, summary
        except Exception as exc:
            log.warning("Gemini %s failed: %s", model, exc)

    return None


def translate_pair(en_title: str, en_desc: str) -> tuple[str, str]:
    ai_result = translate_with_gemini(en_title, en_desc)
    if ai_result:
        return ai_result

    title_fa = translate(en_title, "fa")
    desc_fa = translate(en_desc[:700], "fa") if en_desc else ""
    return title_fa, desc_fa


# ---------------------------------------------------------------------------
# RSS collection and news ranking
# ---------------------------------------------------------------------------

def item_image(element: ET.Element) -> str:
    enclosure = element.find("enclosure")
    if enclosure is not None:
        url = (enclosure.get("url") or "").strip()
        kind = (enclosure.get("type") or "").lower()
        if url and (
            kind.startswith("image")
            or url.split("?")[0].lower().endswith(
                (".jpg", ".jpeg", ".png", ".webp", ".gif")
            )
        ):
            return url

    for tag in (MEDIA_NS + "content", MEDIA_NS + "thumbnail"):
        media = element.find(tag)
        if media is not None:
            url = (media.get("url") or "").strip()
            if url:
                return url

    return ""


def fetch_items() -> list[dict]:
    collected: list[dict] = []

    for source_name, feed_url in SOURCES:
        try:
            root = ET.fromstring(http_get(feed_url, timeout=25, retries=2))
        except Exception as exc:
            log.warning("RSS source %s failed: %s", source_name, exc)
            continue

        for element in root.iter("item"):
            title = clean(element.findtext("title"))
            link = (element.findtext("link") or "").strip()

            description = (
                element.findtext("description")
                or element.findtext(CONTENT_NS + "encoded")
                or ""
            )
            description = clean(description)
            description = re.sub(
                r"\s*The post .*? appeared first on [^.]*\.",
                "",
                description,
                flags=re.IGNORECASE,
            ).strip()

            if not title or not link:
                continue

            collected.append({
                "title": title,
                "link": link,
                "desc": description,
                "source": source_name,
                "image": item_image(element),
                "categories": [
                    (category.text or "").strip()
                    for category in element.findall("category")
                ],
            })

    # Deduplicate exact links returned by multiple feeds.
    unique = {}
    for item in collected:
        unique.setdefault(item["link"], item)

    return list(unique.values())


def importance(item: dict) -> int:
    words = set(re.findall(r"[a-z0-9-]+", item.get("title", "").lower()))
    score = 3 * len(words & HIGH_WORDS) + len(words & MID_WORDS)

    categories = " ".join(item.get("categories") or []).lower()
    if any(word in categories for word in ("breaking", "editor", "featured")):
        score += 3

    return score


def title_tokens(title: str) -> set[str]:
    words = re.findall(r"[a-z0-9]+", (title or "").lower())
    return {word for word in words if word not in STOPWORDS and len(word) > 2}


def is_duplicate(tokens: set[str], old_titles: list[str]) -> bool:
    if not tokens:
        return False

    for old_title in old_titles:
        old_tokens = set(old_title.split())
        smaller = min(len(tokens), len(old_tokens))
        if smaller < 3:
            continue
        if len(tokens & old_tokens) / smaller >= 0.65:
            return True

    return False


# ---------------------------------------------------------------------------
# Bilingual news message
# ---------------------------------------------------------------------------

def build_message(item: dict, dry_run: bool = False) -> str:
    en_title = item["title"]
    en_desc = item.get("desc", "")

    # Dry-run still performs translation so the preview shows the real bilingual layout.
    # It only prevents Telegram publishing and changes to seen/daily state.
    title_fa, desc_fa = translate_pair(en_title, en_desc)

    title_fa = fix_mixed_rtl(normalize_persian(fa_digits(title_fa)))
    desc_fa = fix_mixed_rtl(normalize_persian(fa_digits(desc_fa)))

    title_fa = title_fa.strip() or en_title
    desc_fa = desc_fa.strip()

    esc = html.escape
    source = esc(item.get("source", "News source"))
    link = esc(item["link"], quote=True)

    footer = (
        f"{RLM}━━━━━━━━━━━━━━━━━━\n"
        f"🔗 <b>منبع / Source:</b> <a href=\"{link}\">{source}</a>\n"
        f"🌐 <b>CryptoGraph Global</b>\n"
        f"📡 <a href=\"{CHANNEL_URL}\">@{esc(CHANNEL_HANDLE)}</a>"
    )

    # Telegram photo captions are limited to 1024 characters.
    limit = PHOTO_CAPTION_LIMIT if item.get("image") else TEXT_LIMIT

    fa_heading = (
        f"{RLM}🇮🇷 <b>نسخه فارسی | اخبار ارز دیجیتال</b>\n\n"
        f"⚡ <b>{esc(title_fa)}</b>"
    )
    if desc_fa:
        fa_heading += f"\n\n{esc(desc_fa)}"

    en_heading = (
        f"🇬🇧 <b>ENGLISH EDITION | CRYPTO NEWS</b>\n\n"
        f"⚡ <b>{esc(en_title)}</b>"
    )
    if en_desc:
        en_heading += f"\n\n{esc(en_desc)}"

    def compose(fa_text: str, en_text: str) -> str:
        return (
            fa_text
            + "\n\n"
            + "<blockquote>"
            + en_text
            + "</blockquote>"
            + "\n\n"
            + footer
        )

    message = compose(fa_heading, en_heading)

    if len(message) > limit:
        # Shorten both summaries while retaining both original headlines.
        fa_summary_room = max(120, int((limit - 500) * 0.45))
        en_summary_room = max(120, int((limit - 500) * 0.55))

        fa_heading = (
            f"{RLM}🇮🇷 <b>نسخه فارسی | اخبار ارز دیجیتال</b>\n\n"
            f"⚡ <b>{esc(trim_text(title_fa, 220))}</b>"
        )
        if desc_fa:
            fa_heading += f"\n\n{esc(trim_text(desc_fa, fa_summary_room))}"

        en_heading = (
            f"🇬🇧 <b>ENGLISH EDITION | CRYPTO NEWS</b>\n\n"
            f"⚡ <b>{esc(trim_text(en_title, 220))}</b>"
        )
        if en_desc:
            en_heading += f"\n\n{esc(trim_text(en_desc, en_summary_room))}"

        message = compose(fa_heading, en_heading)

    if len(message) > limit:
        # Last-resort compact version, still bilingual.
        fa_heading = (
            f"{RLM}🇮🇷 <b>فارسی</b>\n"
            f"<b>{esc(trim_text(title_fa, 180))}</b>\n"
            f"{esc(trim_text(desc_fa, 180))}"
        )
        en_heading = (
            f"🇬🇧 <b>ENGLISH</b>\n"
            f"<b>{esc(trim_text(en_title, 180))}</b>\n"
            f"{esc(trim_text(en_desc, 180))}"
        )
        message = compose(fa_heading, en_heading)

    item["_title_fa"] = title_fa
    return message


# ---------------------------------------------------------------------------
# Market prices (TGJU)
# ---------------------------------------------------------------------------

TGJU_URL = "https://call1.tgju.org/ajax.json"


def tgju_current() -> dict:
    data = json.loads(http_get(TGJU_URL, timeout=25, retries=2).decode("utf-8"))
    return data.get("current") or {}


def tg_value(current: dict, key: str) -> float | None:
    value = current.get(key) or {}
    raw = str(value.get("p") or "").replace(",", "").strip()
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def tg_percent(current: dict, key: str) -> float:
    value = current.get(key) or {}
    try:
        return float(value.get("dp") or 0)
    except (TypeError, ValueError):
        return 0.0


def fa_num(value: float, decimals: int = 2) -> str:
    try:
        result = f"{float(value):,.{decimals}f}"
    except (TypeError, ValueError):
        return ""
    return fa_digits(result.replace(",", "٬").replace(".", "٫"))


def fa_price(rial: float, decimals: int = 0) -> str:
    return fa_num(float(rial) / 10.0, decimals)


def en_price(value: float, decimals: int = 2) -> str:
    return f"{float(value):,.{decimals}f}"


def price_change_bilingual(current: dict, key: str) -> tuple[str, str]:
    percent = tg_percent(current, key)
    if percent > 0:
        return (
            f" 🟢 ▲ {fa_num(abs(percent), 1)}٪",
            f" 🟢 ▲ +{percent:.2f}%",
        )
    if percent < 0:
        return (
            f" 🔴 ▼ {fa_num(abs(percent), 1)}٪",
            f" 🔴 ▼ {percent:.2f}%",
        )
    return "", ""


def build_prices_message() -> str:
    try:
        current = tgju_current()
    except Exception as exc:
        log.warning("TGJU price request failed: %s", exc)
        return ""

    iran_assets = [
        ("₿", "بیت‌کوین", "crypto-bitcoin-irr"),
        ("Ξ", "اتریوم", "crypto-ethereum-irr"),
        ("💵", "تتر", "crypto-tether-irr"),
        ("💲", "دلار آمریکا", "price_dollar_rl"),
        ("🥇", "طلای ۱۸ عیار (هر گرم)", "tgju_gold_irg18"),
        ("🪙", "سکه امامی", "sekee"),
    ]

    world_assets = [
        ("₿", "Bitcoin (BTC)", "crypto-bitcoin"),
        ("Ξ", "Ethereum (ETH)", "crypto-ethereum"),
        ("🥇", "Gold (XAU)", "ons"),
        ("🛢️", "Brent Oil", "oil_brent"),
    ]

    fa_lines = []
    en_lines = []

    for icon, label, key in iran_assets:
        value = tg_value(current, key)
        if value is None:
            continue
        fa_change, en_change = price_change_bilingual(current, key)
        fa_lines.append(
            f"{icon} <b>{label}:</b> {fa_price(value)} تومان{fa_change}"
        )
        en_label = {
            "بیت‌کوین": "Bitcoin",
            "اتریوم": "Ethereum",
            "تتر": "Tether",
            "دلار آمریکا": "US Dollar",
            "طلای ۱۸ عیار (هر گرم)": "18K Gold (per gram)",
            "سکه امامی": "Emami Coin",
        }.get(label, label)
        en_lines.append(
            f"{icon} <b>{en_label}:</b> "
            f"{en_price(value / 10, 0)} toman{en_change}"
        )

    global_lines = []
    for icon, label, key in world_assets:
        value = tg_value(current, key)
        if value is None:
            continue
        fa_change, en_change = price_change_bilingual(current, key)
        global_lines.append(
            f"{icon} <b>{label}:</b> ${en_price(value, 2)}{en_change}"
        )

    if not fa_lines and not global_lines:
        return ""

    sections = [
        f"{RLM}📊 <b>نبض بازار | MARKET WATCH</b>",
        f"{RLM}━━━━━━━━━━━━━━━━━━",
    ]

    if fa_lines:
        sections.append(f"{RLM}🇮🇷 <b>بازار ایران | IRAN MARKET</b>")
        sections.extend(fa_lines)

    if en_lines:
        sections.append(f"{RLM}🇬🇧 <b>IRAN MARKET — ENGLISH</b>")
        sections.extend(en_lines)

    if global_lines:
        sections.append(f"{RLM}🌍 <b>بازار جهانی | GLOBAL MARKET</b>")
        sections.extend(global_lines)

    sections.extend([
        f"{RLM}━━━━━━━━━━━━━━━━━━",
        f"📡 <a href=\"{CHANNEL_URL}\">@{esc_html(CHANNEL_HANDLE)}</a>",
        "<i>اطلاعات بازار برای آگاهی‌رسانی است؛ قیمت‌ها ممکن است با تأخیر همراه باشند.</i>",
        "<i>Market data is for information only and may be delayed.</i>",
    ])

    return "\n".join(sections)[:TEXT_LIMIT]


def esc_html(value: str) -> str:
    return html.escape(value, quote=True)


# ---------------------------------------------------------------------------
# Digest
# ---------------------------------------------------------------------------

def send_digest(dry_run: bool = False, force: bool = False) -> int:
    daily = load_daily()

    if daily.get("date") != today_str():
        return 0
    if not force and daily.get("digest_sent") == today_str():
        return 0

    items = daily.get("items", [])[-5:]
    if not items:
        return 0

    lines = [
        f"{RLM}🗞 <b>خلاصه اخبار امروز | DAILY CRYPTO DIGEST</b>",
        f"{RLM}📅 {fa_digits(today_str())}",
        f"{RLM}━━━━━━━━━━━━━━━━━━",
    ]

    for index, item in enumerate(items, start=1):
        title_fa = normalize_persian(item.get("title_fa") or item.get("title") or "")
        title_en = item.get("title_en") or ""
        link = esc_html(item.get("link", ""))
        lines.append(
            f"{fa_digits(str(index))}. "
            f"<a href=\"{link}\"><b>{esc_html(title_fa)}</b></a>\n"
            f"<i>{esc_html(title_en)}</i>"
        )

    lines.extend([
        f"{RLM}━━━━━━━━━━━━━━━━━━",
        f"📡 <a href=\"{CHANNEL_URL}\">@{esc_html(CHANNEL_HANDLE)}</a>",
    ])

    message = "\n\n".join(lines)[:TEXT_LIMIT]

    if dry_run:
        print("\n" + "=" * 60)
        print("DAILY DIGEST PREVIEW")
        print(message)
    else:
        send_telegram(message)
        daily["digest_sent"] = today_str()
        save_daily(daily)

    log.info("Digest %s (%d items)", "previewed" if dry_run else "sent", len(items))
    return 1


def send_prices(dry_run: bool = False) -> int:
    message = build_prices_message()
    if not message:
        log.warning("No market price data available")
        return 0

    if dry_run:
        print("\n" + "=" * 60)
        print("MARKET PRICES PREVIEW")
        print(message)
    else:
        send_telegram(message)

    log.info("Market prices %s", "previewed" if dry_run else "sent")
    return 1


# ---------------------------------------------------------------------------
# Main news publishing cycle
# ---------------------------------------------------------------------------

def run_once(
    dry_run: bool = False,
    limit: int | None = None,
    newest_first: bool = True,
) -> int:
    seen = load_seen()
    items = fetch_items()

    if newest_first:
        # RSS feeds generally return newest first; sort order is kept as received.
        pass
    else:
        items.reverse()

    fresh = [item for item in items if item["link"] not in seen]

    # Rank by importance, preserving feed order for ties.
    fresh.sort(key=importance, reverse=True)

    # Ignore low-priority items permanently so they do not clog the queue.
    candidates = []
    for item in fresh:
        if importance(item) < 3:
            if not dry_run:
                seen[item["link"]] = time.time()
            continue
        candidates.append(item)

    cap = MAX_PER_RUN if limit is None else max(0, limit)
    to_post = candidates[:cap]

    if not to_post:
        if not dry_run:
            save_seen(seen)
        log.info("No eligible new news")
        return 0

    titles = load_titles()
    daily = load_daily()

    if daily.get("date") != today_str():
        daily = {
            "date": today_str(),
            "digest_sent": "",
            "items": [],
        }

    posted = 0

    for item in to_post:
        if len(daily.get("items", [])) >= DAILY_MAX:
            log.warning("Daily publication limit reached; remaining items stay queued")
            break

        tokens = title_tokens(item["title"])
        if is_duplicate(tokens, titles):
            log.info("Duplicate skipped: %s", item["title"][:90])
            if not dry_run:
                seen[item["link"]] = time.time()
            continue

        try:
            message = build_message(item, dry_run=dry_run)
        except Exception as exc:
            log.error("Could not build message for %s: %s", item["title"][:80], exc)
            continue

        if dry_run:
            print("\n" + "=" * 60)
            print("BILINGUAL NEWS PREVIEW")
            print(message)
            # Do not mark as seen or modify persistent state in dry-run mode.
        else:
            try:
                if item.get("image"):
                    try:
                        send_telegram_photo(item["image"], message)
                    except Exception as exc:
                        log.warning("Photo send failed; trying text fallback: %s", exc)
                        send_telegram(message)
                else:
                    send_telegram(message)
            except Exception as exc:
                log.error("Telegram send failed for %s: %s", item["title"][:80], exc)
                continue

            # Mark as seen only after successful publication.
            seen[item["link"]] = time.time()
            titles.append(" ".join(sorted(tokens)))
            save_seen(seen)
            save_titles(titles)

            daily.setdefault("items", []).append({
                "title_fa": item.get("_title_fa", item["title"]),
                "title_en": item["title"],
                "link": item["link"],
            })
            daily["items"] = daily["items"][-30:]
            save_daily(daily)

        posted += 1

        if not dry_run and posted < len(to_post):
            time.sleep(max(0, POST_DELAY))

    if not dry_run:
        save_seen(seen)

    log.info("%s %d news item(s)", "Previewed" if dry_run else "Published", posted)
    return posted


# ---------------------------------------------------------------------------
# Source diagnostics and process control
# ---------------------------------------------------------------------------

def check_sources() -> int:
    total = 0
    for name, url in SOURCES:
        try:
            root = ET.fromstring(http_get(url, timeout=25, retries=2))
            count = sum(1 for _ in root.iter("item"))
            print(f"OK   {name:16s} {count:4d} items")
            total += count
        except Exception as exc:
            print(f"FAIL {name:16s} {exc}")

    return 0 if total else 1


def install_signals() -> None:
    def handler(signum, _frame):
        global _STOP
        log.info("Received signal %s; stopping after current operation", signum)
        _STOP = True

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, handler)
        except (ValueError, OSError):
            pass


def setup_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="CryptoGraph Global bilingual Persian/English Telegram news bot"
    )
    parser.add_argument("--once", action="store_true", help="Run one news cycle")
    parser.add_argument("--loop", action="store_true", help="Run continuously")
    parser.add_argument(
        "--interval",
        type=int,
        default=DEFAULT_INTERVAL,
        help="Minutes between cycles in loop mode",
    )
    parser.add_argument("--dry-run", action="store_true", help="Preview only; do not send or save seen state")
    parser.add_argument("--limit", type=int, default=None, help="Maximum news items in this run")
    parser.add_argument("--oldest-first", action="store_true", help="Process older RSS entries first")
    parser.add_argument("--digest", action="store_true", help="Publish daily digest now")
    parser.add_argument("--prices", action="store_true", help="Publish market prices now")
    parser.add_argument("--check-sources", action="store_true", help="Test RSS sources")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)

    setup_logging(args.verbose)

    if args.check_sources:
        return check_sources()

    if not args.dry_run:
        missing = []
        if not TELEGRAM_BOT_TOKEN:
            missing.append("TELEGRAM_BOT_TOKEN")
        if not TELEGRAM_CHANNEL_ID:
            missing.append("TELEGRAM_CHANNEL_ID")
        if missing:
            log.error("Missing environment variables: %s", ", ".join(missing))
            return 1

    if args.prices:
        send_prices(dry_run=args.dry_run)
        return 0

    if args.digest:
        send_digest(dry_run=args.dry_run, force=True)
        return 0

    newest_first = not args.oldest_first

    if args.loop and not args.once:
        install_signals()
        log.info("CryptoGraph Global started")
        log.info("Channel: @%s", CHANNEL_HANDLE)
        log.info("Checking every %s minute(s)", args.interval)

        while not _STOP:
            try:
                run_once(
                    dry_run=args.dry_run,
                    limit=args.limit,
                    newest_first=newest_first,
                )
            except Exception:
                log.exception("News cycle failed")

            try:
                if digest_due():
                    send_digest(dry_run=args.dry_run)
            except Exception:
                log.exception("Daily digest failed")

            if _STOP:
                break

            for _ in range(max(1, args.interval) * 60):
                if _STOP:
                    break
                time.sleep(1)

    else:
        run_once(
            dry_run=args.dry_run,
            limit=args.limit,
            newest_first=newest_first,
        )
        if digest_due():
            try:
                send_digest(dry_run=args.dry_run)
            except Exception:
                log.exception("Digest failed")

    return 0


if __name__ == "__main__":
    sys.exit(main())
