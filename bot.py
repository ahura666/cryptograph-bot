#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
CryptoGraph - Bilingual Crypto News Telegram Bot (professional edition)
Python 3.10+ | Standard library only

Features:
- Persian + English news posts
- RSS and Atom feed support
- Breaking / Important / News labels
- Optional Gemini translation with free translation fallbacks
- Uppercase English acronyms (SEC, ETF, BTC, IPO, etc.) remain unchanged
- Branded high-resolution market heatmap with trend legend
- Duplicate detection
- Telegram photo and text publishing
- Daily digest
- Market prices through TGJU and CoinGecko, plus Fear & Greed index
- Dry-run and source diagnostics
"""

from __future__ import annotations

import argparse
import html
import json
import logging
import math
import os
import re
import secrets
import signal
import struct
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime

from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any

try:
    from zoneinfo import ZoneInfo
    TEHRAN_TZ: tzinfo = ZoneInfo("Asia/Tehran")
except Exception:
    TEHRAN_TZ = timezone(timedelta(hours=3, minutes=30))


# ============================================================
# CONFIGURATION
# ============================================================

log = logging.getLogger("cryptograph")

CHANNEL_HANDLE = "CryptoGraphMedia"
CHANNEL_URL = f"https://t.me/{CHANNEL_HANDLE}"

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHANNEL_ID", "").strip()
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()

SOURCES = [
    ("Cointelegraph", "https://cointelegraph.com/rss"),
]

BASE_DIR = Path(__file__).resolve().parent

SEEN_FILE = BASE_DIR / "seen.json"
TITLES_FILE = BASE_DIR / "seen_titles.json"
DAILY_FILE = BASE_DIR / "daily.json"


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        log.warning("Invalid value for %s; using %s", name, default)
        return default


DIGEST_HOUR = min(23, max(0, _env_int("DIGEST_HOUR", 21)))
DAILY_MAX = max(1, _env_int("DAILY_MAX", 24))
IMPORTANT_MIN_SCORE = max(0, _env_int("IMPORTANT_MIN_SCORE", 3))
MAX_PER_RUN = max(1, _env_int("MAX_PER_RUN", 1))
POST_DELAY = max(0, _env_int("POST_DELAY", 60))

PHOTO_CAPTION_LIMIT = 950
TEXT_LIMIT = 3900

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 Chrome/120 Safari/537.36"
)

CONTENT_NS = "{http://purl.org/rss/1.0/modules/content/}encoded"
MEDIA_NS = "{http://search.yahoo.com/mrss/}"

FA_DIGITS_TABLE = str.maketrans(
    "0123456789",
    "۰۱۲۳۴۵۶۷۸۹"
)

RLM = "\u200f"
LRI = "\u2066"
PDI = "\u2069"

BIDI_RE = re.compile(r"[\u200e\u200f\u202a-\u202e\u2066-\u2069]")


# ============================================================
# TIME AND FILES
# ============================================================

def now_tehran() -> datetime:
    return datetime.now(tz=TEHRAN_TZ)


def today_str() -> str:
    return now_tehran().strftime("%Y-%m-%d")


def digest_due() -> bool:
    return now_tehran().hour >= DIGEST_HOUR


def atomic_write_json(path: Path, data: Any) -> None:
    """Persist JSON atomically without sharing a predictable temporary name."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            log.debug("Could not remove temporary file %s", tmp, exc_info=True)


def load_json(path: Path, default: Any) -> Any:
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default
    except Exception as e:
        log.warning("Cannot read %s: %s", path.name, e)
        return default


def load_seen() -> dict[str, float]:
    data = load_json(SEEN_FILE, {})

    if isinstance(data, dict):
        result = {}

        for key, value in data.items():
            try:
                result[str(key)] = float(value)
            except (TypeError, ValueError):
                continue

        return result

    if isinstance(data, list):
        now = time.time()
        return {str(x): now for x in data}

    return {}


def save_seen(seen: dict[str, float]) -> None:
    if len(seen) > 3000:
        seen = dict(
            sorted(seen.items(), key=lambda x: x[1])[-3000:]
        )

    atomic_write_json(SEEN_FILE, seen)


def load_titles() -> list[str]:
    data = load_json(TITLES_FILE, [])

    if not isinstance(data, list):
        return []

    return [item for item in data if isinstance(item, str)]


def save_titles(titles: list[str]) -> None:
    atomic_write_json(TITLES_FILE, titles[-300:])


def load_daily() -> dict:
    data = load_json(DAILY_FILE, {})
    return data if isinstance(data, dict) else {}


def save_daily(data: dict) -> None:
    atomic_write_json(DAILY_FILE, data)


# ============================================================
# HTTP
# ============================================================

class PermanentHTTPError(RuntimeError):
    pass


def http_get(
    url: str,
    params: dict | None = None,
    timeout: int = 25,
    retries: int = 3,
    backoff: float = 2.0,
    max_bytes: int | None = None,
) -> bytes:

    if params:
        separator = "&" if "?" in url else "?"
        url += separator + urllib.parse.urlencode(params)

    req = urllib.request.Request(
        url,
        headers={"User-Agent": UA}
    )

    last_error: Exception | None = None

    for attempt in range(retries):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as response:
                if max_bytes is None:
                    return response.read()
                return response.read(max_bytes)

        except urllib.error.HTTPError as e:
            if 400 <= e.code < 500 and e.code != 429:
                raise PermanentHTTPError(
                    f"HTTP {e.code}: {url}"
                ) from e

            last_error = e

        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last_error = e

        if attempt + 1 < retries:
            time.sleep(backoff * (attempt + 1))

    raise RuntimeError(f"HTTP request failed: {last_error}")


def http_post_json(
    url: str,
    payload: dict,
    timeout: int = 30,
    retries: int = 3,
    backoff: float = 2.0,
    headers: dict[str, str] | None = None,
) -> dict:

    body = json.dumps(
        payload,
        ensure_ascii=False
    ).encode("utf-8")

    last_error: Exception | None = None

    for attempt in range(retries):
        request_headers = {
            "User-Agent": UA,
            "Content-Type": "application/json",
        }
        if headers:
            request_headers.update(headers)
        req = urllib.request.Request(
            url,
            data=body,
            headers=request_headers,
            method="POST",
        )

        try:
            with urllib.request.urlopen(req, timeout=timeout) as response:
                data = json.loads(response.read().decode("utf-8", "replace"))
                if not isinstance(data, dict):
                    raise RuntimeError("The HTTP API returned a non-object JSON response")
                return data

        except urllib.error.HTTPError as e:
            error_body = e.read().decode("utf-8", "replace")

            if e.code == 429:
                wait = 5
                try:
                    data = json.loads(error_body)
                    wait = int(
                        data.get("parameters", {}).get("retry_after", 5)
                    ) + 1
                except Exception:
                    pass

                log.warning("HTTP rate limit. Waiting %s seconds.", wait)
                last_error = RuntimeError("HTTP rate limit: retry budget exhausted")
                if attempt + 1 < retries:
                    time.sleep(wait)
                    continue
                break

            if 400 <= e.code < 500:
                raise PermanentHTTPError(
                    f"HTTP {e.code}: {error_body[:200]}"
                ) from e

            last_error = e

        except (
            urllib.error.URLError,
            TimeoutError,
            OSError,
            json.JSONDecodeError,
        ) as e:
            last_error = e

        if attempt + 1 < retries:
            time.sleep(backoff * (attempt + 1))

    raise RuntimeError(f"HTTP POST failed: {last_error}")


# ============================================================
# TELEGRAM
# ============================================================

def _tg_rate_limit_wait(data: Any, default: int = 5) -> int:
    try:
        return int(
            (data or {}).get("parameters", {}).get("retry_after", default)
        ) + 1
    except (AttributeError, TypeError, ValueError):
        return default + 1


def _tg_call(
    method: str,
    token: str,
    payload: dict,
    timeout: int = 25,
    retries: int = 4,
) -> dict:

    url = f"https://api.telegram.org/bot{token}/{method}"

    body = urllib.parse.urlencode(payload).encode()

    last_error: Exception | None = None

    for attempt in range(retries):
        req = urllib.request.Request(
            url,
            data=body,
            headers={
                "User-Agent": UA,
                "Content-Type": "application/x-www-form-urlencoded",
            },
        )

        try:
            with urllib.request.urlopen(req, timeout=timeout) as response:
                raw = response.read().decode("utf-8", "replace")

            data = json.loads(raw)
            if not isinstance(data, dict):
                raise RuntimeError("Telegram returned an invalid JSON response")

            if data.get("ok"):
                return data

            if data.get("error_code") == 429:
                wait = _tg_rate_limit_wait(data)

                log.warning("Telegram rate limit. Waiting %s seconds.", wait)
                last_error = RuntimeError("Telegram rate limit: retry budget exhausted")
                if attempt + 1 < retries:
                    time.sleep(wait)
                    continue
                break

            raise RuntimeError(
                f"Telegram error: {data.get('description', raw[:200])}"
            )

        except urllib.error.HTTPError as e:
            error_body = e.read().decode("utf-8", "replace")

            try:
                data = json.loads(error_body)
            except Exception:
                data = {}

            if e.code == 429 or data.get("error_code") == 429:
                wait = _tg_rate_limit_wait(data)

                log.warning("Telegram rate limit. Waiting %s seconds.", wait)
                last_error = RuntimeError("Telegram rate limit: retry budget exhausted")
                if attempt + 1 < retries:
                    time.sleep(wait)
                    continue
                break

            if 400 <= e.code < 500:
                raise PermanentHTTPError(
                    f"Telegram HTTP {e.code}: {error_body[:200]}"
                ) from e

            last_error = e

        except (
            urllib.error.URLError,
            TimeoutError,
            OSError,
            json.JSONDecodeError,
        ) as e:
            last_error = e

        if attempt + 1 < retries:
            time.sleep(2 * (attempt + 1))

    raise RuntimeError(f"Telegram request failed: {last_error}")


def send_telegram(
    token: str,
    chat_id: str,
    message: str,
) -> None:

    _tg_call(
        "sendMessage",
        token,
        {
            "chat_id": chat_id,
            "text": message,
            "parse_mode": "HTML",
            "disable_web_page_preview": "true",
        },
    )


def send_telegram_photo(
    token: str,
    chat_id: str,
    photo: str,
    caption: str,
) -> None:

    _tg_call(
        "sendPhoto",
        token,
        {
            "chat_id": chat_id,
            "photo": photo,
            "caption": caption,
            "parse_mode": "HTML",
        },
    )


# ============================================================
# TEXT CLEANING AND PERSIAN
# ============================================================

def clean(text: str | None) -> str:
    text = text or ""

    text = re.sub(
        r"(?is)<(script|style).*?>.*?</\1>",
        " ",
        text
    )

    text = re.sub(r"<[^>]+>", " ", text)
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
    (r"رمز\s+نگاری", "رمزنگاری"),
    (r"راه\s+اندازی", "راه‌اندازی"),
    (r"سرمایه\s+گذاری", "سرمایه‌گذاری"),
    (r"ETF\s+نقطه‌ای", "ETF اسپات"),
    (r"بیت‌کوین\s+نقطه‌ای", "بیت‌کوین اسپات"),
    (r"نرخ\s+بهره\s+بهره", "نرخ بهره"),
    (r"\bرالی\b", "روند صعودی"),
    (r"کوین\s+بیس", "کوین‌بیس"),
    (r"استیبل\s+کوین", "استیبل‌کوین"),
    (r"آلت\s+کوین", "آلت‌کوین"),
    (r"میم\s+کوین", "میم‌کوین"),
    (r"بای\s+بیت", "بای‌بیت"),
    (r"هنگ\s+کنگ", "هنگ‌کنگ"),
    (r"سوء\s*استفاده", "سوءاستفاده"),
    (r"تاییدیه", "تأییدیه"),
    (r"تایید", "تأیید"),
    (r"بسته\s+خواهد\s+کرد", "تعطیل خواهد کرد"),
    (r"مدیر\s+عامل", "مدیرعامل"),
    (r"این چیزی است که", "آنچه"),
    (r"سه راهی که", "سه روشی که"),
    (r"ریختند", "سرازیر کردند"),
    (r"مقیاس\s+خاکستری", "گری‌اسکیل"),
    (r"جمینی", "جمنای"),
    (r"ناور\s+مالی", "ناور فایننشال"),
    (r"رکورد\s+([^.؛،]+?)\s+را\s+مشاهده\s+کرد", r"رکورد \1 را ثبت کرد"),
    (r"سهام\s+قراردادهای\s+آتی\s+دائمی", "قراردادهای آتی دائمی سهام"),
    (
        r"(کوین‌بیس|بایننس|بلک‌راک|تتر|کالشی|بیتنسور|سیرکل)\s+"
        r"(مدیر اجرایی|مدیرعامل|مدیر ارشد|سخنگو|بنیان‌گذار|هم‌بنیان‌گذار)",
        r"\2 \1",
    ),
]


def normalize_persian(text: str | None) -> str:
    text = (text or "").replace("ي", "ی").replace("ك", "ک")

    for pattern, replacement in PERSIAN_RULES:
        text = re.sub(pattern, replacement, text)

    text = re.sub(
        r"(?<![\u0600-\u06FF])(ن?می)\s+([\u0600-\u06FF])",
        r"\1‌\2",
        text
    )

    text = re.sub(
        r"([\u0600-\u06FF])\s+(هایی|های|ها)(?![\u0600-\u06FF])",
        r"\1‌\2",
        text
    )

    text = re.sub(
        r"([\u0600-\u06FF]{2,})\s+(تر|ترین)(?![\u0600-\u06FF])",
        r"\1‌\2",
        text
    )

    text = text.replace("...", "…")
    # Do not turn thousands separators in numbers into Persian commas.
    text = re.sub(r"(?<!\d),|,(?!\d)", "،", text)
    text = text.replace(";", "؛")
    text = text.replace("?", "؟")

    text = re.sub(r"\s+([،؛؟!…:.])", r"\1", text)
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
        return f"{RLM}{LRI}{match.group(0)}{PDI}{RLM}"

    text = LATIN_PHRASE_RE.sub(isolate, text)

    lines = []

    for line in text.split("\n"):
        if line.strip():
            lines.append(RLM + line)
        else:
            lines.append(line)

    return "\n".join(lines)


def trim_text(text: str | None, room: int) -> str:
    text = (text or "").strip()

    if room <= 0:
        return ""

    if len(text) <= room:
        return text

    if room <= 8:
        return text[:room]

    cut = text[:room - 1].rstrip()

    if " " in cut:
        cut = cut[:cut.rfind(" ")]

    return cut.rstrip(" ,.;:،؛") + "…"


# ============================================================
# TRANSLATION
# ============================================================

def _google_gtx(text: str, target: str = "fa") -> str:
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
        retries=1,
    )

    data = json.loads(body.decode("utf-8"))

    return "".join(
        part[0]
        for part in data[0]
        if part and part[0]
    ).strip()


def _google_dict_chrome(
    text: str,
    target: str = "fa",
) -> str:

    body = http_get(
        "https://clients5.google.com/translate_a/t",
        {
            "client": "dict-chrome-ex",
            "sl": "en",
            "tl": target,
            "q": text,
        },
        timeout=25,
        retries=1,
    )

    data = json.loads(body.decode("utf-8"))

    if isinstance(data, list) and data:
        if isinstance(data[0], str):
            return data[0].strip()

        if isinstance(data[0], list):
            pieces = []

            for part in data[0]:
                if isinstance(part, str) and part.strip():
                    pieces.append(part.strip())

            return " ".join(pieces).strip()

    return ""


def _google_gtx_proxy(text: str, target: str = "fa") -> str:
    body = http_get(
        "https://translate.google.com/translate_a/single",
        {
            "client": "gtx",
            "sl": "en",
            "tl": target,
            "dt": "t",
            "q": text,
        },
        timeout=25,
        retries=1,
    )

    data = json.loads(body.decode("utf-8"))

    return "".join(
        part[0]
        for part in data[0]
        if part and part[0]
    ).strip()


def _google_clients5(text: str, target: str = "fa") -> str:
    body = http_get(
        "https://clients5.google.com/translate_a/t",
        {
            "client": "gtx",
            "sl": "en",
            "tl": target,
            "q": text,
        },
        timeout=25,
        retries=1,
    )

    data = json.loads(body.decode("utf-8"))

    if isinstance(data, list) and data:
        if isinstance(data[0], str):
            return data[0].strip()

        if isinstance(data[0], list):
            return " ".join(
                part.strip()
                for part in data[0]
                if isinstance(part, str) and part.strip()
            ).strip()

    return ""


def _mymemory(text: str, target: str = "fa") -> str:
    output = []

    for line in text.split("\n"):
        line = line.strip()

        if not line:
            output.append("")
            continue

        parts = []

        while line:
            cut = 450

            if len(line) > cut:
                space = line.rfind(" ", 0, cut)

                if space > 200:
                    cut = space

            chunk = line[:cut]
            line = line[cut:].strip()

            body = http_get(
                "https://api.mymemory.translated.net/get",
                {
                    "q": chunk,
                    "langpair": f"en|{target}",
                },
                timeout=25,
                retries=2,
            )

            data = json.loads(body.decode("utf-8"))

            status = data.get("responseStatus")
            if status not in (None, 200, "200"):
                raise RuntimeError(
                    "MyMemory error: "
                    f"{data.get('responseDetails') or status}"
                )

            translated = (
                data.get("responseData", {}).get("translatedText") or ""
            )

            parts.append(html.unescape(translated).strip())

            if line:
                time.sleep(1)

        output.append(" ".join(parts))

    return "\n".join(output).strip()


def _build_term_regex(
    terms: dict[str, str],
    ignore_case: bool,
) -> re.Pattern | None:

    if not terms:
        return None

    keys = sorted(terms, key=len, reverse=True)
    pattern = "|".join(re.escape(key) for key in keys)
    flags = re.IGNORECASE if ignore_case else 0

    return re.compile(
        rf"(?<![A-Za-z0-9])(?:{pattern})(?:['’]s)?(?![A-Za-z0-9])",
        flags,
    )


def _lookup_term(
    match: re.Match,
    terms: dict[str, str],
    ignore_case: bool,
) -> str:
    raw = re.sub(r"['’]s$", "", match.group(0))
    key = raw.lower() if ignore_case else raw
    return terms.get(key, raw)


_ACRONYM_RE = re.compile(
    r"(?<![A-Za-z0-9])[A-Z]{2,}[0-9]*s?(?![A-Za-z0-9])"
)


PRESERVED_ACRONYMS = {
    "SEC", "ETF", "ETFS", "BTC", "ETH", "XRP", "SOL", "BNB",
    "DOGE", "USDT", "USDC", "NFT", "NFTS", "DAO", "CFTC",
    "FOMC", "IPO", "CPI", "GDP", "AI", "US", "USA", "EU",
    "UK", "UAE", "FED", "AML", "KYC", "ATH", "ATL", "NYSE",
    "CME", "FTX", "OKX", "RWA", "DEX", "CEX", "TVL", "APY",
    "APR", "MEV", "EVM", "FDV", "OI", "LSD", "LST", "PCE",
    "API", "RSS", "USD", "U.S.", "CEO", "CFO", "CTO", "COO",
}


def _is_acronym_token(raw: str) -> bool:
    """Preserve known all-caps abbreviations, not ordinary ALL-CAPS words."""
    word = re.sub(r"['’]s$", "", raw or "")
    if word.endswith("S") and word[:-1] in PRESERVED_ACRONYMS:
        word = word[:-1]
    elif word.endswith("s") and word[:-1].upper() in PRESERVED_ACRONYMS:
        word = word[:-1]
    return word.upper() in PRESERVED_ACRONYMS and word.isupper()


_PROTECTED_ACRONYM_PATTERN = re.compile(
    r"(?<![A-Za-z0-9])(?:U\.S\.|[A-Z]{2,}[0-9]*s?)(?![A-Za-z0-9])"
)


def _mask_known_acronyms(text: str) -> tuple[str, dict[str, str]]:
    """Hide approved uppercase abbreviations before sending text to an LLM."""
    replacements: dict[str, str] = {}

    def replace(match: re.Match) -> str:
        acronym = match.group(0)
        if not _is_acronym_token(acronym):
            return acronym
        placeholder = f"ZXQACR{len(replacements)}QXZ"
        replacements[placeholder] = acronym
        return placeholder

    return _PROTECTED_ACRONYM_PATTERN.sub(replace, text or ""), replacements


def _restore_known_acronyms(text: str, replacements: dict[str, str]) -> str:
    for placeholder, acronym in replacements.items():
        text = text.replace(placeholder, acronym)
    return text


def _mask_terms(text: str) -> tuple[str, dict[str, str]]:
    """Hide English terms behind placeholders so the translator keeps them."""
    replacements: dict[str, str] = {}
    counter = 0

    for regex, terms, ignore_case in (
        (_MASK_RE_CASE, EN_FA_TERMS_MASK_CASE, False),
        (_MASK_RE_ANY_CASE, EN_FA_TERMS_MASK, True),
    ):
        if regex is None:
            continue

        def replace(
            match: re.Match,
            terms: dict[str, str] = terms,
            ignore_case: bool = ignore_case,
        ) -> str:
            nonlocal counter
            fa = _lookup_term(match, terms, ignore_case)
            placeholder = f"QZX{counter}XQ"
            counter += 1
            replacements[placeholder] = fa
            return f" {placeholder} "

        text = regex.sub(replace, text)

    # Preserve known acronyms only. Ordinary ALL-CAPS words are still
    # translated, so a publisher's uppercase headline is not left in English.
    def keep_acronym(match: re.Match) -> str:
        nonlocal counter
        raw = match.group(0)
        if not _is_acronym_token(raw):
            return raw
        placeholder = f"QZX{counter}XQ"
        counter += 1
        replacements[placeholder] = raw
        return f" {placeholder} "

    text = _ACRONYM_RE.sub(keep_acronym, text)

    text = re.sub(r"[ \t]{2,}", " ", text)
    return text, replacements


def _unmask_terms(text: str, replacements: dict[str, str]) -> str:
    for placeholder, fa in replacements.items():
        text = re.sub(
            re.escape(placeholder),
            lambda _match, fa=fa: fa,
            text,
            flags=re.IGNORECASE,
        )

    return re.sub(r"[ \t]{2,}", " ", text).strip()


def _apply_persian_terms(text: str) -> str:
    """Replace English terms that the translator left in Latin script."""
    for regex, terms, ignore_case in (
        (_TERM_RE_CASE, EN_FA_TERMS_CASE, False),
        (_TERM_RE_ANY_CASE, EN_FA_TERMS_ANY_CASE, True),
    ):
        if regex is None:
            continue

        text = regex.sub(
            lambda match, terms=terms, ic=ignore_case: (
                match.group(0)
                if _is_acronym_token(match.group(0))
                else _lookup_term(match, terms, ic)
            ),
            text,
        )

    return text


_RATE_LIMIT_UNTIL = 0.0
_RATE_LIMIT_COOLDOWN = 180.0


def _is_rate_limit(error: Exception) -> bool:
    text = str(error).lower()
    return "429" in text or "too many requests" in text


def translate(text: str, target: str = "fa") -> str:
    global _RATE_LIMIT_UNTIL

    text = (text or "").strip()

    if not text:
        return ""

    masked = text
    terms: dict[str, str] = {}

    if target == "fa":
        masked, terms = _mask_terms(text)

    def finish(result: str) -> str:
        # Replace known terms while all-caps words are still hidden.
        if target == "fa":
            result = _apply_persian_terms(result)

        if terms:
            result = _unmask_terms(result, terms)

        return result

    translators = [
        ("Google Translate (google.com)", _google_gtx_proxy),
        ("Google GTX", _google_gtx),
        ("Google clients5", _google_clients5),
        ("Google Dictionary", _google_dict_chrome),
        ("MyMemory", _mymemory),
    ]

    # Shared hosting IPs are frequently rate-limited. Try each provider once,
    # then apply a cooldown instead of sleeping for over a minute per article.
    if time.time() < _RATE_LIMIT_UNTIL:
        remaining = int(_RATE_LIMIT_UNTIL - time.time())
        raise RuntimeError(
            f"Translation providers are cooling down ({remaining}s remaining)"
        )

    all_rate_limited = True
    errors: list[str] = []

    for name, function in translators:
        try:
            result = function(masked, target)
            if result:
                _RATE_LIMIT_UNTIL = 0.0
                return finish(result)
            all_rate_limited = False
        except Exception as e:
            errors.append(f"{name}: {e}")
            if not _is_rate_limit(e):
                all_rate_limited = False
            log.warning("%s translation failed: %s", name, e)

    if all_rate_limited:
        _RATE_LIMIT_UNTIL = time.time() + _RATE_LIMIT_COOLDOWN
        log.warning(
            "All translation services are rate-limited; cooling down for %d seconds.",
            int(_RATE_LIMIT_COOLDOWN),
        )

    detail = "; ".join(errors[-3:])
    raise RuntimeError("All translation services failed" + (f": {detail}" if detail else ""))


# Gemini 2.5 Flash was retired for general use in December 2026.
GEMINI_MODELS = [
    "gemini-3.8-flash",
    "gemini-3.5-flash-lite",
]


_GEMINI_KEY_INVALID = False


def _clean_gemini_text(value: Any) -> str:
    text = str(value or "").strip()
    text = re.sub(r"^[*_`\s]+|[*_`\s]+$", "", text)
    return text.strip().strip('"“”')


def _gemini_key_invalid(error: Exception) -> bool:
    text = str(error).lower()
    return any(
        marker in text
        for marker in (
            "api key not valid",
            "api_key_invalid",
            "api key expired",
            "invalid api key",
        )
    )


def translate_with_gemini(
    en_title: str,
    en_desc: str,
) -> tuple[str, str] | None:

    global _GEMINI_KEY_INVALID

    if not GEMINI_API_KEY or _GEMINI_KEY_INVALID:
        return None

    masked_title, title_acronyms = _mask_known_acronyms(en_title)
    masked_desc, desc_acronyms = _mask_known_acronyms(en_desc)

    prompt = (
        "You are a senior Persian financial news editor for a Telegram channel. "
        "Translate the English crypto news below into natural, fluent Persian "
        "that a Persian-speaking crypto reader expects from a news agency.\n"
        "Rules:\n"
        "1. Do not translate word by word. Rewrite each sentence so it sounds natural in Persian.\n"
        "2. The title must be natural Persian, short and news-like. "
        "IMPORTANT: preserve every all-uppercase English acronym exactly as written "
        "in the source, including SEC, ETF, ETFs, BTC, ETH, XRP, IPO and FOMC. "
        "Never translate, transliterate, change the case of, or omit these acronyms.\n"
        "3. Write the summary as one or two clear Persian sentences that keep the numbers and facts.\n"
        "4. Use these Persian names for ordinary words and title-case names: "
        "Bitcoin=بیت‌کوین, Ethereum=اتریوم, Solana=سولانا, Dogecoin=دوج‌کوین, "
        "spot ETF=صندوق قابل معامله اسپات ETF, Fed=فدرال رزرو, "
        "stablecoin=استیبل‌کوین, staking=استیکینگ, airdrop=ایردراپ, whale=نهنگ, "
        "exploit=حمله هکری, token=توکن, BlackRock=بلک‌راک, Coinbase=کوین‌بیس, "
        "Binance=بایننس, Tether=تتر, Strategy=شرکت استراتژی, inflows=ورود سرمایه, "
        "rally=روند صعودی.\n"
        "5. Do not edit or remove protected tokens such as ZXQACR0QXZ. "
        "They stand for all-uppercase abbreviations and must be copied exactly.\n"
        '6. Return only JSON: {"title": "...", "summary": "..."}.\n\n'
        f"English title: {masked_title}\n\n"
        f"English summary: {masked_desc[:700]}"
    )

    for model in GEMINI_MODELS:
        try:
            url = (
                "https://generativelanguage.googleapis.com/v1beta/"
                f"models/{model}:generateContent"
            )

            payload = {
                "contents": [
                    {
                        "parts": [
                            {"text": prompt}
                        ]
                    }
                ],
                "generationConfig": {
                    "responseMimeType": "application/json",
                    "temperature": 0.2,
                },
            }

            data = http_post_json(
                url,
                payload,
                timeout=30,
                headers={"x-goog-api-key": GEMINI_API_KEY},
            )

            candidates = data.get("candidates") or []

            if not candidates:
                continue

            parts = (
                (candidates[0].get("content") or {})
                .get("parts") or []
            )

            texts = []

            for part in parts:
                if not isinstance(part, dict) or part.get("thought"):
                    continue

                chunk = part.get("text") or ""

                if chunk:
                    texts.append(chunk)

            raw = "".join(texts).strip()

            if not raw:
                continue

            # Some Gemini models wrap JSON in a markdown code fence.
            raw = re.sub(
                r"^```(?:json)?\s*|\s*```$",
                "",
                raw,
                flags=re.IGNORECASE,
            ).strip()

            try:
                result = json.loads(raw)
            except json.JSONDecodeError:
                match = re.search(r"\{.*\}", raw, re.DOTALL)

                if not match:
                    continue

                result = json.loads(match.group(0))

            if not isinstance(result, dict):
                continue

            title = _clean_gemini_text(result.get("title"))
            summary = _clean_gemini_text(result.get("summary"))
            title = _restore_known_acronyms(title, title_acronyms)
            summary = _restore_known_acronyms(summary, desc_acronyms)

            if title:
                return title, summary

        except Exception as e:
            if _gemini_key_invalid(e):
                _GEMINI_KEY_INVALID = True
                log.warning(
                    "Gemini API key is invalid; using fallback translation."
                )
                break

            log.warning("Gemini %s failed: %s", model, e)

    return None


# English terms that machine translation handles badly or leaves in Latin.
# They are hidden behind placeholders before translation and restored to the
# Persian name after it. Unknown proper nouns stay in Latin script.
EN_FA_TERMS_ANY_CASE = {
    # phrases first (longest match wins)
    "spot bitcoin etf": "صندوق قابل معامله اسپات بیت‌کوین ETF",
    "spot ethereum etf": "صندوق قابل معامله اسپات اتریوم ETF",
    "spot solana etf": "صندوق قابل معامله اسپات سولانا ETF",
    "spot xrp etf": "صندوق قابل معامله اسپات ریپل ETF",
    "spot etf": "صندوق قابل معامله اسپات ETF",
    "all-time high": "سقف تاریخی",
    "proof-of-reserves": "اثبات ذخایر",
    "cold wallet": "کیف پول سرد",
    "hot wallet": "کیف پول گرم",
    "seed phrase": "عبارت بازیابی",
    "private key": "کلید خصوصی",
    "smart contract": "قرارداد هوشمند",
    "cross-chain bridge": "پل بین‌زنجیره‌ای",
    "yield farming": "کشاورزی بازده",
    "rug pull": "فرار نقدینگی",
    "bull run": "روند صعودی",
    "rally": "روند صعودی",
    "new": "جدید",
    "approved": "تأییدشده",
    "approval": "تأیید",
    "announces": "اعلام می‌کند",
    "bullish": "صعودی",
    "bearish": "نزولی",
    "bear market": "بازار نزولی",
    "market cap": "ارزش بازار",
    "staking rewards": "پاداش‌های استیکینگ",
    "hash rate": "هش‌ریت",
    "meme coins": "میم‌کوین‌ها",
    "meme coin": "میم‌کوین",
    "layer 2": "لایه ۲",
    # crypto words
    "hashrate": "هش‌ریت",
    "halving": "هاوینگ",
    "staking": "استیکینگ",
    "staked": "استیک‌شده",
    "airdrops": "ایردراپ‌ها",
    "airdrop": "ایردراپ",
    "mainnet": "مین‌نت",
    "testnet": "تست‌نت",
    "altcoins": "آلت‌کوین‌ها",
    "altcoin": "آلت‌کوین",
    "stablecoins": "استیبل‌کوین‌ها",
    "stablecoin": "استیبل‌کوین",
    "perps": "قراردادهای آتی دائمی",
    "whales": "نهنگ‌ها",
    "whale": "نهنگ",
    "exploited": "هک شد",
    "exploits": "حمله‌های هکری",
    "exploit": "حمله هکری",
    "custody": "نگهداری",
    "yield": "بازده",
    "minting": "ضرب",
    "minted": "ضرب‌شده",
    "mint": "ضرب",
    "tokenized": "توکنیزه",
    "tokens": "توکن‌ها",
    "token": "توکن",
    "spot": "اسپات",
    "execs": "مدیران اجرایی",
    "exec": "مدیر اجرایی",
    "bitcoin": "بیت‌کوین",
    "ethereum": "اتریوم",
    "solana": "سولانا",
    "dogecoin": "دوج‌کوین",
    # companies and people
    "naver financial": "ناور فایننشال",
    "satoshi nakamoto": "ساتوشی ناکاموتو",
    "goldman sachs": "گلدمن ساکس",
    "morgan stanley": "مورگان استنلی",
    "federal reserve": "فدرال رزرو",
    "white house": "کاخ سفید",
    "wall street": "وال‌استریت",
    "new york": "نیویورک",
    "hong kong": "هنگ‌کنگ",
    "el salvador": "السالوادور",
    "south korea": "کره جنوبی",
    "north korea": "کره شمالی",
    "saudi arabia": "عربستان سعودی",
    "united arab emirates": "امارات",
    "united states": "آمریکا",
    "donald trump": "دونالد ترامپ",
    "supreme court": "دیوان عالی",
    "elon musk": "ایلان ماسک",
    "blackrock": "بلک‌راک",
    "coinbase": "کوین‌بیس",
    "binance": "بایننس",
    "tether": "تتر",
    "ripple": "ریپل",
    "microstrategy": "مایکرواستراتژی",
    "grayscale": "گری‌اسکیل",
    "kraken": "کراکن",
    "bybit": "بای‌بیت",
    "robinhood": "رابینهود",
    "polymarket": "پالی‌مارکت",
    "kalshi": "کالشی",
    "upbit": "آپ‌بیت",
    "dunamu": "دونامو",
    "naver": "ناور",
    "bitfinex": "بیت‌فینکس",
    "bitstamp": "بیت‌استمپ",
    "kucoin": "کوکوین",
    "bittensor": "بیتنسور",
    "zcash": "زی‌کش",
    "21shares": "۲۱شرز",
    "fidelity": "فیدلیتی",
    "vaneck": "ون‌اک",
    "vanguard": "ونگارد",
    "paypal": "پی‌پال",
    "tesla": "تسلا",
    "nvidia": "انویدیا",
    "jpmorgan": "جی‌پی‌مورگان",
    "nasdaq": "نزدک",
    "ftx": "اف‌تی‌اکس",
    "celsius": "سلسیوس",
    "trump": "ترامپ",
    "congress": "کنگره",
    "senate": "سنا",
    "treasury": "وزارت خزانه‌داری",
    "okx": "اوکی‌ایکس",
    "gemini": "جمنای",
    "circle": "سیرکل",
}

EN_FA_TERMS_CASE = {
    "spot Bitcoin ETF": "صندوق قابل معامله اسپات بیت‌کوین ETF",
    "SEC": "کمیسیون بورس آمریکا",
    "CFTC": "کمیسیون معاملات آتی کالا",
    "FOMC": "کمیته بازار آزاد فدرال",
    "Fed": "فدرال رزرو",
    "ETFs": "صندوق‌های قابل معامله",
    "ETF": "صندوق قابل معامله",
    "IPO": "عرضه اولیه سهام",
    "CPI": "شاخص قیمت مصرف‌کننده",
    "GDP": "تولید ناخالص داخلی",
    "AI": "هوش مصنوعی",
    "US": "آمریکا",
    "USA": "آمریکا",
    "U.S.": "آمریکا",
    "EU": "اتحادیه اروپا",
    "UK": "بریتانیا",
    "UAE": "امارات",
    "BTC": "بیت‌کوین",
    "ETH": "اتریوم",
    "SOL": "سولانا",
    "XRP": "ریپل",
    "DOGE": "دوج‌کوین",
    "BNB": "بی‌ان‌بی",
    "USDT": "تتر",
    "USDC": "یو‌اس‌دی‌سی",
    "NFTs": "توکن‌های غیرمثلی",
    "NFT": "توکن غیرمثلی",
    "DeFi": "امور مالی غیرمتمرکز",
    "DAO": "سازمان خودگردان غیرمتمرکز",
    "KYC": "احراز هویت",
    "AML": "مبارزه با پول‌شویی",
    "ATH": "سقف تاریخی",
    "NYSE": "بورس نیویورک",
    "CME": "بورس کالای شیکاگو",
    "Strategy": "شرکت استراتژی",
}

# Only terms that Google Translate mangles, drops, or leaves in Latin get a
# pre-translation placeholder. Inline Persian words in an English sentence
# can disturb the word order, so this list stays small.
EN_FA_TERMS_MASK = {
    "spot bitcoin etf": "صندوق قابل معامله اسپات بیت‌کوین ETF",
    "spot ethereum etf": "صندوق قابل معامله اسپات اتریوم ETF",
    "spot solana etf": "صندوق قابل معامله اسپات سولانا ETF",
    "spot xrp etf": "صندوق قابل معامله اسپات ریپل ETF",
    "spot etf": "صندوق قابل معامله اسپات ETF",
    "fomc minutes": "صورت‌جلسه کمیته بازار آزاد فدرال",
    "fed minutes": "صورت‌جلسه فدرال رزرو",
    "bitcoin etf": "صندوق قابل معامله بیت‌کوین ETF",
    "ethereum etf": "صندوق قابل معامله اتریوم ETF",
    "solana etf": "صندوق قابل معامله سولانا ETF",
    "xrp etf": "صندوق قابل معامله ریپل ETF",
    "files for": "درخواست ثبت",
    "staking rewards": "پاداش‌های استیکینگ",
    "privacy proofs": "اثبات‌های حفظ حریم خصوصی",
    "cold wallet": "کیف پول سرد",
    "hot wallet": "کیف پول گرم",
    "seed phrase": "عبارت بازیابی",
    "private key": "کلید خصوصی",
    "smart contract": "قرارداد هوشمند",
    "cross-chain bridge": "پل بین‌زنجیره‌ای",
    "yield farming": "کشاورزی بازده",
    "rug pull": "فرار نقدینگی",
    "bull run": "روند صعودی",
    "bear market": "بازار نزولی",
    "market cap": "ارزش بازار",
    "meme coins": "میم‌کوین‌ها",
    "meme coin": "میم‌کوین",
    "layer 2": "لایه ۲",
    "hash rate": "هش‌ریت",
    "hashrate": "هش‌ریت",
    "halving": "هاوینگ",
    "staking": "استیکینگ",
    "staked": "استیک‌شده",
    "airdrops": "ایردراپ‌ها",
    "airdrop": "ایردراپ",
    "mainnet": "مین‌نت",
    "testnet": "تست‌نت",
    "perps": "قراردادهای آتی دائمی",
    "custody": "نگهداری",
    "minting": "ضرب",
    "minted": "ضرب‌شده",
    "mints": "ضرب می‌کند",
    "mint": "ضرب",
    "tokenized": "توکنیزه",
    "tokens": "توکن‌ها",
    "token": "توکن",
    "spot": "اسپات",
}

EN_FA_TERMS_MASK_CASE = {
    "Strategy": "شرکت استراتژی",
    "Circle": "سیرکل",
}

_TERM_RE_CASE = _build_term_regex(EN_FA_TERMS_CASE, False)
_TERM_RE_ANY_CASE = _build_term_regex(EN_FA_TERMS_ANY_CASE, True)
_MASK_RE_CASE = _build_term_regex(EN_FA_TERMS_MASK_CASE, False)
_MASK_RE_ANY_CASE = _build_term_regex(EN_FA_TERMS_MASK, True)


def persian_only_headline(text: str) -> str:
    """Persianize known terms while preserving uppercase acronyms verbatim.

    Compound terms are translated as a whole (for example, "spot ETF" becomes
    "صندوق قابل معامله اسپات ETF"); standalone acronyms such as SEC and ETF
    retain their original spelling and capitalization.
    """
    text = _apply_persian_terms(text or "")
    text = re.sub(r"\s+", " ", text)
    text = re.sub(r"\s+([،؛؟!…:.])", r"\1", text)
    text = re.sub(r"([،؛:])\s*([،؛:])", r"\1", text)
    return text.strip(" ،؛:-")


def translate_pair(
    en_title: str,
    en_desc: str,
) -> tuple[str, str]:

    # Prefer Gemini when an API key is configured; keep the free translation
    # providers as a transparent fallback if Gemini is unavailable.
    if GEMINI_API_KEY and not _GEMINI_KEY_INVALID:
        gemini_result = translate_with_gemini(en_title, en_desc)
        if gemini_result and gemini_result[0].strip():
            title_fa, desc_fa = gemini_result
            title_fa = _apply_persian_terms(title_fa)
            desc_fa = _apply_persian_terms(desc_fa)
            return title_fa, desc_fa

    title_fa = translate(en_title)
    desc_fa = ""

    if en_desc:
        try:
            desc_fa = translate(en_desc[:700])
        except Exception as e:
            log.warning("Description translation failed: %s", e)

    return title_fa, desc_fa


# ============================================================
# NEWS IMPORTANCE
# ============================================================

STOPWORDS = {
    "the", "a", "an", "of", "to", "in", "for", "on", "and",
    "or", "is", "are", "as", "at", "by", "with", "from",
    "after", "amid", "over", "its", "it", "this", "that",
    "says", "say", "new", "will", "has", "have", "be",
    "not", "but", "into", "about", "how", "why",
}

HIGH_WORDS = {
    "sec", "etf", "etfs", "hack", "hacked", "hacker",
    "exploit", "stolen", "theft", "lawsuit", "court",
    "judge", "regulator", "regulation", "ban", "banned",
    "bankruptcy", "bankrupt", "crash", "plunge", "collapse",
    "blackrock", "coinbase", "binance", "tether",
    "sanctions", "war", "fed", "fomc", "record",
    "billion", "approval", "approved", "fraud", "arrested",
    "shutdown", "emergency", "default", "breach",
    "investigation", "settlement", "liquidation",
    "outage", "delisting", "delist", "rejected", "cftc",
    "treasury", "acquisition", "merger", "ipo", "insolvency",
    "contagion", "reserves", "proof-of-reserves", "depeg",
    "depegged", "attack", "vulnerability", "critical",
    "record-high",
}

MID_WORDS = {
    "bitcoin", "ethereum", "solana", "xrp", "rally",
    "surge", "million", "whale", "whales", "stablecoin",
    "stablecoins", "institutional", "partnership",
    "acquisition", "launch", "airdrop", "upgrade",
    "inflows", "outflows", "mining", "price",
}


def importance(item: dict) -> int:
    title = (item.get("title") or "").lower()

    words = set(re.findall(r"[a-z0-9-]+", title))

    score = (
        3 * len(words & HIGH_WORDS)
        + len(words & MID_WORDS)
    )

    categories = " ".join(
        item.get("categories") or []
    ).lower()

    if any(
        word in categories
        for word in ("breaking", "editor", "featured")
    ):
        score += 3

    return score


def importance_label(item: dict) -> str:
    """Return a concise Persian-only importance label."""
    score = importance(item)

    if score >= 6:
        return "🚨 خبر فوری"
    if score >= 3:
        return "⭐ خبر مهم"
    return "📰 خبر"


# ============================================================
# DUPLICATE DETECTION
# ============================================================

def title_tokens(title: str) -> set[str]:
    words = re.findall(
        r"[a-z0-9]+",
        (title or "").lower()
    )

    return {
        word
        for word in words
        if word not in STOPWORDS and len(word) > 2
    }


def is_duplicate(
    tokens: set[str],
    seen_titles: list[str],
) -> bool:

    if not tokens:
        return False

    for old_raw in seen_titles:
        old = set(str(old_raw).split())

        smaller = min(len(tokens), len(old))

        if smaller < 3:
            continue

        similarity = len(tokens & old) / smaller

        if similarity >= 0.65:
            return True

    return False


# ============================================================
# RSS AND ATOM
# ============================================================

def local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def child_text(element: ET.Element, names: tuple[str, ...]) -> str:
    for child in element:
        if local_name(child.tag) in names:
            if child.text:
                return child.text.strip()

    return ""


def item_image(element: ET.Element) -> str:
    """Extract the image URL supplied by the RSS/Atom feed."""
    for child in element.iter():
        tag = local_name(child.tag)

        if tag in ("thumbnail", "content"):
            url = (child.get("url") or "").strip()
            if url.startswith(("https://", "http://")):
                return url

        if tag == "enclosure":
            url = (child.get("url") or "").strip()
            kind = (child.get("type") or "").lower()
            if url.startswith(("https://", "http://")):
                if kind.startswith("image") or re.search(
                    r"\.(jpg|jpeg|png|webp|gif)(?:\?|$)",
                    url,
                    re.I,
                ):
                    return url

    return ""


def article_page_image(article_url: str) -> str:
    """Find the article's own social-preview image when RSS has no image."""
    if not article_url.startswith(("https://", "http://")):
        return ""

    try:
        raw = http_get(
            article_url,
            timeout=12,
            retries=1,
            max_bytes=1_500_000,
        )
        page = raw.decode("utf-8", errors="replace")
    except Exception as exc:
        log.debug("Could not inspect article image metadata: %s", exc)
        return ""

    patterns = [
        r"""<meta[^>]+property=["']og:image(?::url)?["'][^>]+content=["']([^"']+)["']""",
        r"""<meta[^>]+content=["']([^"']+)["'][^>]+property=["']og:image(?::url)?["']""",
        r"""<meta[^>]+name=["']twitter:image(?::src)?["'][^>]+content=["']([^"']+)["']""",
        r"""<meta[^>]+content=["']([^"']+)["'][^>]+name=["']twitter:image(?::src)?["']""",
    ]

    for pattern in patterns:
        match = re.search(pattern, page, re.I)
        if not match:
            continue
        image_url = html.unescape(match.group(1).strip())
        image_url = urllib.parse.urljoin(article_url, image_url)
        parsed = urllib.parse.urlparse(image_url)
        if parsed.scheme in ("http", "https") and parsed.netloc:
            return image_url

    return ""


def parse_published(value: str | None) -> float:
    """Return a comparable Unix timestamp for RSS/Atom dates; unknown dates sort last."""
    value = (value or "").strip()
    if not value:
        return 0.0

    try:
        dt = parsedate_to_datetime(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except (TypeError, ValueError, OverflowError):
        pass

    try:
        normalized = value.replace("Z", "+00:00")
        dt = datetime.fromisoformat(normalized)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except (TypeError, ValueError, OverflowError):
        return 0.0


def parse_feed(
    root: ET.Element,
    source_name: str,
) -> list[dict]:

    result = []

    for element in root.iter():
        tag = local_name(element.tag)

        if tag not in ("item", "entry"):
            continue

        title = child_text(element, ("title",))

        link = ""
        fallback_link = ""

        for child in element:
            if local_name(child.tag) != "link":
                continue

            href = (child.get("href") or "").strip()
            text = (child.text or "").strip()
            candidate = href or text

            if not candidate:
                continue

            rel = (child.get("rel") or "").strip().lower()

            if not rel or rel == "alternate":
                link = candidate
                break

            if not fallback_link:
                fallback_link = candidate

        link = link or fallback_link

        description = child_text(
            element,
            ("description", "summary", "content", "encoded"),
        )
        published = child_text(
            element,
            ("pubdate", "published", "updated", "date", "issued"),
        )

        title = clean(title)
        description = clean(description)

        if not title or not link:
            continue

        if not link.startswith(("http://", "https://")):
            continue

        description = re.sub(
            r"\s*The post .*? appeared first on [^.]*\.",
            "",
            description,
            flags=re.I,
        ).strip()

        categories = []

        for child in element:
            if local_name(child.tag) == "category":
                value = (
                    child.get("term")
                    or child.text
                    or ""
                ).strip()

                if value:
                    categories.append(value)

        result.append({
            "title": title,
            "link": link,
            "desc": description,
            "source": source_name,
            "image": item_image(element),
            "categories": categories,
            "published_ts": parse_published(published),
            "published_raw": published,
        })

    return result


def fetch_items() -> list[dict]:
    items = []

    for source_name, url in SOURCES:
        try:
            raw = http_get(
                url,
                timeout=25,
                retries=2,
            )

            root = ET.fromstring(raw)

            source_items = parse_feed(root, source_name)

            log.info(
                "%s: received %d items",
                source_name,
                len(source_items),
            )

            items.extend(source_items)

        except Exception as e:
            log.warning(
                "Source %s failed: %s",
                source_name,
                e,
            )

    # Remove repeated links inside the same collection.
    unique = []
    links = set()

    for item in items:
        if item["link"] in links:
            continue

        links.add(item["link"])
        unique.append(item)

    return unique


# ============================================================
# NEWS MESSAGE FORMAT
# ============================================================

def build_message(
    item: dict,
    dry_run: bool = False,
) -> str:
    """Build a clean bilingual Telegram post with real line breaks."""
    en_title = clean(item.get("title"))
    en_desc = clean(item.get("desc"))

    translated = True

    if dry_run:
        # Dry-run intentionally avoids network translation.
        title_fa = en_title
        desc_fa = en_desc
    else:
        try:
            title_fa, desc_fa = translate_pair(en_title, en_desc)
        except Exception as e:
            # Never drop a news item because translation is unavailable.
            # In dry-run, show the original English text.
            if not dry_run:
                # Do not post a news item without its Persian text.
                # Raise so the item stays unseen and is tried again next run.
                log.warning(
                    "Translation failed; item will be retried later: %s",
                    e,
                )
                raise

            translated = False
            title_fa, desc_fa = en_title, ""

    if translated:
        title_fa = fa_digits(title_fa)
        desc_fa = fa_digits(desc_fa)

    if not dry_run and translated:
        title_fa = persian_only_headline(title_fa)
        desc_fa = persian_only_headline(desc_fa)

    title_fa = normalize_persian(title_fa)
    desc_fa = normalize_persian(desc_fa)

    if not title_fa.strip():
        title_fa = "عنوان خبر در دسترس نیست"

    esc = html.escape

    link = esc(item["link"], quote=True)
    source = esc(item.get("source", "CryptoGraph"))

    footer = (
        f"{RLM}منبع: <a href=\"{link}\">{source}</a>\n"
        f"{RLM}<a href=\"{CHANNEL_URL}\">@{CHANNEL_HANDLE}</a>"
    )

    has_photo = bool(item.get("image"))
    limit = PHOTO_CAPTION_LIMIT if has_photo else TEXT_LIMIT
    fa_room = 260 if has_photo else 650
    en_room = 260 if has_photo else 650

    while True:
        fa_description = esc(trim_text(desc_fa, fa_room))
        en_description = esc(trim_text(en_desc, en_room))

        parts = [
            f"{RLM}{importance_label(item)}",
            f"{RLM}<b>{esc(title_fa)}</b>",
        ]

        if fa_description:
            parts.extend(["", f"{RLM}{fa_description}"])

        parts.extend([
            "",
            f"<blockquote><b>{esc(en_title)}</b>",
        ])

        if en_description:
            parts.extend(["", en_description])

        parts.append("</blockquote>")
        parts.append("")
        parts.append(footer)

        message = "\n".join(parts)

        if len(message) <= limit:
            break

        if fa_room == 0 and en_room == 0:
            short_fa_title = esc(trim_text(title_fa, 150))
            short_en_title = esc(trim_text(en_title, 150))
            message = (
                f"{RLM}⚡ <b>{short_fa_title}</b>\n\n"
                f"<blockquote><b>{short_en_title}</b></blockquote>\n\n"
                f"{footer}"
            )
            break

        fa_room = max(0, int(fa_room * 0.7))
        en_room = max(0, int(en_room * 0.7))

    item["_title_fa"] = title_fa
    return message


# ============================================================
# MARKET PRICES
# ============================================================

TGJU_URL = "https://call1.tgju.org/ajax.json"
COINGECKO_GLOBAL_URL = "https://api.coingecko.com/api/v3/global"
FEAR_GREED_URL = "https://api.alternative.me/fng/"

_FEAR_GREED_FA = {
    "Extreme Fear": "ترس شدید",
    "Fear": "ترس",
    "Neutral": "خنثی",
    "Greed": "طمع",
    "Extreme Greed": "طمع شدید",
}


_FA_WEEKDAYS = [
    "شنبه", "یکشنبه", "دوشنبه", "سه‌شنبه",
    "چهارشنبه", "پنجشنبه", "جمعه",
]
_FA_MONTHS = [
    "فروردین", "اردیبهشت", "خرداد", "تیر", "مرداد", "شهریور",
    "مهر", "آبان", "آذر", "دی", "بهمن", "اسفند",
]


def gregorian_to_jalali(gy: int, gm: int, gd: int) -> tuple[int, int, int]:
    g_d_m = [0, 31, 59, 90, 120, 151, 181, 212, 243, 273, 304, 334]
    gy2 = gy + 1 if gm > 2 else gy
    days = (
        355666 + (365 * gy)
        + ((gy2 + 3) // 4) - ((gy2 + 99) // 100) + ((gy2 + 399) // 400)
        + gd + g_d_m[gm - 1]
    )
    jy = -1595 + (33 * (days // 12053))
    days %= 12053
    jy += 4 * (days // 1461)
    days %= 1461
    if days > 365:
        jy += (days - 1) // 365
        days = (days - 1) % 365
    if days < 186:
        jm = 1 + (days // 31)
        jd = 1 + (days % 31)
    else:
        jm = 7 + ((days - 186) // 30)
        jd = 1 + ((days - 186) % 30)
    return jy, jm, jd


def iran_datetime_line() -> str:
    now = now_tehran()
    jy, jm, jd = gregorian_to_jalali(now.year, now.month, now.day)
    weekday = _FA_WEEKDAYS[(now.weekday() + 2) % 7]
    date_text = (
        f"{weekday} {fa_digits(str(jd))} {_FA_MONTHS[jm - 1]} "
        f"{fa_digits(str(jy))}"
    )
    clock = fa_digits(now.strftime("%H:%M"))
    return f"{RLM}{date_text} • ساعت {clock} به وقت تهران"


def build_fear_greed_lines() -> list[str]:
    try:
        raw = http_get(
            FEAR_GREED_URL,
            params={"limit": 2},
            timeout=25,
            retries=2,
        )
        data = json.loads(raw.decode("utf-8")).get("data") or []
    except Exception as e:
        log.warning("Fear & Greed request failed: %s", e)
        return []

    if not data:
        return []

    try:
        value = int(float(data[0].get("value")))
    except (TypeError, ValueError, AttributeError):
        return []

    label_en = str(data[0].get("value_classification") or "")
    label_fa = _FEAR_GREED_FA.get(label_en, label_en)

    line = f"{RLM}<b>{fa_digits(str(value))} از ۱۰۰</b>"

    if label_fa:
        line += f" — {label_fa}"

    if len(data) > 1:
        try:
            prev = int(float(data[1].get("value")))
        except (TypeError, ValueError, AttributeError):
            prev = None

        if prev is not None and prev != value:
            line += f" (دیروز {fa_digits(str(prev))})"

    return [line]


def coingecko_global() -> dict:
    data = json.loads(
        http_get(
            COINGECKO_GLOBAL_URL,
            timeout=25,
            retries=2,
        ).decode("utf-8")
    )

    if not isinstance(data, dict):
        raise RuntimeError("CoinGecko global response is not an object")
    payload = data.get("data") or {}
    return payload if isinstance(payload, dict) else {}


def _finite_float(value: Any, default: float | None = None) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return number if math.isfinite(number) else default


def usd_compact(value: float) -> str:
    value = _finite_float(value)
    if value is None:
        return ""

    if value >= 1e12:
        return f"${value / 1e12:.2f}T"

    if value >= 1e9:
        return f"${value / 1e9:.2f}B"

    if value >= 1e6:
        return f"${value / 1e6:.2f}M"

    return f"${value:,.2f}"


def build_coingecko_lines() -> list[str]:
    try:
        data = coingecko_global()
    except Exception as e:
        log.warning("CoinGecko request failed: %s", e)
        return []

    if not data:
        return []

    lines: list[str] = []

    total_cap = data.get("total_market_cap") or {}
    market_cap = _finite_float(total_cap.get("usd") if isinstance(total_cap, dict) else None)

    if market_cap is not None:
        change = _finite_float(data.get("market_cap_change_percentage_24h_usd"), 0.0) or 0.0
        change_text = ""
        if change:
            sign = "+" if change > 0 else ""
            change_text = f" <b>{sign}{change:.2f}%</b>"
        lines.append(
            f"{RLM}ارزش کل بازار: "
            f"<b>{usd_compact(market_cap)}</b>{change_text}"
        )

    dominance = data.get("market_cap_percentage") or {}
    if not isinstance(dominance, dict):
        dominance = {}

    btc_dom = _finite_float(dominance.get("btc"))
    if btc_dom is not None:
        lines.append(f"{RLM}سهم بیت‌کوین: <b>{btc_dom:.1f}%</b>")

    eth_dom = _finite_float(dominance.get("eth"))
    if eth_dom is not None:
        lines.append(f"{RLM}سهم اتریوم: <b>{eth_dom:.1f}%</b>")

    total_volume = data.get("total_volume") or {}
    volume = total_volume.get("usd") if isinstance(total_volume, dict) else None
    if _finite_float(volume) is not None:
        lines.append(f"{RLM}حجم ۲۴ ساعته: <b>{usd_compact(volume)}</b>")

    return lines


def tgju_current() -> dict:
    data = json.loads(
        http_get(
            TGJU_URL,
            timeout=25,
            retries=2,
        ).decode("utf-8")
    )

    return data.get("current") or {}


def tg_value(
    current: dict,
    key: str,
) -> float | None:

    value = current.get(key) or {}
    if not isinstance(value, dict):
        return None
    raw = str(value.get("p") or "").replace(",", "").strip()
    return _finite_float(raw)


def tg_percent(
    current: dict,
    key: str,
) -> float:

    value = current.get(key) or {}
    if not isinstance(value, dict):
        return 0.0
    return _finite_float(value.get("dp"), 0.0) or 0.0


def fa_num(
    value: float,
    decimals: int = 2,
) -> str:

    number = _finite_float(value)
    if number is None:
        return ""
    text = f"{number:,.{decimals}f}"

    text = text.replace(",", "٬").replace(".", "٫")

    return fa_digits(text)


def fa_price(
    rial: float,
    decimals: int = 0,
) -> str:

    return fa_num(
        float(rial) / 10.0,
        decimals,
    )


def en_price(
    value: float,
    decimals: int = 2,
) -> str:

    return f"{float(value):,.{decimals}f}"


def fa_change(
    current: dict,
    key: str,
) -> str:

    pct = tg_percent(current, key)

    if pct == 0:
        return ""

    sign = "+" if pct > 0 else "−"

    return (
        f" {LRI}{sign}{fa_num(abs(pct), 1)}٪{PDI}"
    )


def en_change(
    current: dict,
    key: str,
) -> str:

    pct = tg_percent(current, key)

    if pct == 0:
        return ""

    sign = "+" if pct > 0 else ""

    return f" <b>{sign}{pct:.2f}%</b>"


def build_prices_message() -> str:
    try:
        current = tgju_current()
    except Exception as e:
        log.warning("TGJU request failed: %s", e)
        current = {}

    iran_assets = [
        ("بیت‌کوین", "crypto-bitcoin-irr"),
        ("اتریوم", "crypto-ethereum-irr"),
        ("تتر", "crypto-tether-irr"),
        ("دلار آمریکا", "price_dollar_rl"),
        ("طلای ۱۸ عیار", "tgju_gold_irg18"),
        ("سکه امامی", "sekee"),
    ]

    iran_lines = []

    for label, key in iran_assets:
        value = tg_value(current, key)

        if value is None:
            continue

        iran_lines.append(
            f"{RLM}{label}: "
            f"<b>{fa_price(value)} تومان</b>"
            f"{fa_change(current, key)}"
        )

    cg_lines = build_coingecko_lines()
    fg_lines = build_fear_greed_lines()

    if not iran_lines and not cg_lines and not fg_lines:
        return ""

    divider = f"{RLM}━━━━━━━━━━━━━━━━━━"

    sections: list[str] = []

    header = "\n".join(
        [
            f"{RLM}<b>نبض بازار کریپتو</b>",
            iran_datetime_line(),
        ]
    )
    sections.append(header)

    if iran_lines:
        sections.append(
            "\n".join(
                [f"{RLM}<b>بازار ایران</b>", *iran_lines]
            )
        )

    if cg_lines:
        sections.append(
            "\n".join(
                [
                    f"{RLM}<b>بازار کریپتو</b>",
                    *cg_lines,
                ]
            )
        )

    if fg_lines:
        sections.append(
            "\n".join(
                [
                    f"{RLM}<b>شاخص ترس و طمع</b>",
                    *fg_lines,
                ]
            )
        )

    parts = [f"\n{divider}\n".join(sections)]

    parts.append(
        f'{RLM}<a href="{CHANNEL_URL}">@{CHANNEL_HANDLE}</a>'
    )

    # Never slice raw HTML: it can cut a tag or entity and Telegram will reject it.
    return "\n".join(parts)


# ============================================================
# MARKET HEATMAP IMAGE
# ============================================================

COINGECKO_MARKETS_URL = "https://api.coingecko.com/api/v3/coins/markets"
HEATMAP_FILE = BASE_DIR / "heatmap.png"

# 5x7 bitmap font so the image needs no external library.
_FONT = {
    "A": ("01110", "10001", "10001", "11111", "10001", "10001", "10001"),
    "B": ("11110", "10001", "10001", "11110", "10001", "10001", "11110"),
    "C": ("01110", "10001", "10000", "10000", "10000", "10001", "01110"),
    "D": ("11110", "10001", "10001", "10001", "10001", "10001", "11110"),
    "E": ("11111", "10000", "10000", "11110", "10000", "10000", "11111"),
    "F": ("11111", "10000", "10000", "11110", "10000", "10000", "10000"),
    "G": ("01110", "10001", "10000", "10111", "10001", "10001", "01111"),
    "H": ("10001", "10001", "10001", "11111", "10001", "10001", "10001"),
    "I": ("11111", "00100", "00100", "00100", "00100", "00100", "11111"),
    "J": ("00111", "00010", "00010", "00010", "00010", "10010", "01100"),
    "K": ("10001", "10010", "10100", "11000", "10100", "10010", "10001"),
    "L": ("10000", "10000", "10000", "10000", "10000", "10000", "11111"),
    "M": ("10001", "11011", "10101", "10101", "10001", "10001", "10001"),
    "N": ("10001", "11001", "10101", "10011", "10001", "10001", "10001"),
    "O": ("01110", "10001", "10001", "10001", "10001", "10001", "01110"),
    "P": ("11110", "10001", "10001", "11110", "10000", "10000", "10000"),
    "Q": ("01110", "10001", "10001", "10001", "10101", "10010", "01101"),
    "R": ("11110", "10001", "10001", "11110", "10100", "10010", "10001"),
    "S": ("01111", "10000", "10000", "01110", "00001", "00001", "11110"),
    "T": ("11111", "00100", "00100", "00100", "00100", "00100", "00100"),
    "U": ("10001", "10001", "10001", "10001", "10001", "10001", "01110"),
    "V": ("10001", "10001", "10001", "10001", "10001", "01010", "00100"),
    "W": ("10001", "10001", "10001", "10101", "10101", "11011", "10001"),
    "X": ("10001", "10001", "01010", "00100", "01010", "10001", "10001"),
    "Y": ("10001", "10001", "01010", "00100", "00100", "00100", "00100"),
    "Z": ("11111", "00001", "00010", "00100", "01000", "10000", "11111"),
    "0": ("01110", "10001", "10011", "10101", "11001", "10001", "01110"),
    "1": ("00100", "01100", "00100", "00100", "00100", "00100", "01110"),
    "2": ("01110", "10001", "00001", "00010", "00100", "01000", "11111"),
    "3": ("11111", "00010", "00100", "00010", "00001", "10001", "01110"),
    "4": ("00010", "00110", "01010", "10010", "11111", "00010", "00010"),
    "5": ("11111", "10000", "11110", "00001", "00001", "10001", "01110"),
    "6": ("00110", "01000", "10000", "11110", "10001", "10001", "01110"),
    "7": ("11111", "00001", "00010", "00100", "01000", "01000", "01000"),
    "8": ("01110", "10001", "10001", "01110", "10001", "10001", "01110"),
    "9": ("01110", "10001", "10001", "01111", "00001", "00010", "01100"),
    "%": ("11001", "11010", "00010", "00100", "01000", "01011", "10011"),
    ".": ("00000", "00000", "00000", "00000", "00000", "01100", "01100"),
    "-": ("00000", "00000", "00000", "11111", "00000", "00000", "00000"),
    "+": ("00000", "00100", "00100", "11111", "00100", "00100", "00000"),
    "/": ("00001", "00010", "00010", "00100", "01000", "01000", "10000"),
    ":": ("00000", "01100", "01100", "00000", "01100", "01100", "00000"),
    "|": ("00100", "00100", "00100", "00100", "00100", "00100", "00100"),
    "_": ("00000", "00000", "00000", "00000", "00000", "00000", "11111"),
    " ": ("00000", "00000", "00000", "00000", "00000", "00000", "00000"),
}


def fetch_market_coins(limit: int = 40) -> list[dict]:
    limit = min(100, max(3, int(limit)))
    raw = http_get(
        COINGECKO_MARKETS_URL,
        params={
            "vs_currency": "usd",
            "order": "market_cap_desc",
            "per_page": limit,
            "page": 1,
            "price_change_percentage": "24h",
        },
        timeout=25,
        retries=2,
    )

    rows = json.loads(raw.decode("utf-8")) or []
    if not isinstance(rows, list):
        raise RuntimeError("CoinGecko markets response is not a list")

    coins = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        symbol = str(row.get("symbol") or "").strip().upper()[:5]
        if not symbol:
            continue

        try:
            pct = float(row.get("price_change_percentage_24h") or 0)
            if not math.isfinite(pct):
                pct = 0.0
        except (TypeError, ValueError):
            pct = 0.0

        try:
            market_cap = float(row.get("market_cap") or 0)
            if not math.isfinite(market_cap) or market_cap < 0:
                market_cap = 0.0
        except (TypeError, ValueError):
            market_cap = 0.0

        coins.append({"symbol": symbol, "pct": pct, "market_cap": market_cap})

    return coins


def _heat_color(pct: float) -> tuple[int, int, int]:
    if abs(pct) < 0.05:
        return (70, 76, 86)

    t = min(abs(pct), 10.0) / 10.0

    if pct > 0:
        return (int(18 + 20 * t), int(95 + 100 * t), int(50 + 20 * t))

    return (int(110 + 125 * t), int(24 + 16 * t), int(30 + 20 * t))


def _fill_rect(
    pixels: bytearray,
    width: int,
    x0: int,
    y0: int,
    x1: int,
    y1: int,
    color: tuple[int, int, int],
) -> None:
    x0 = max(0, min(width, int(x0)))
    x1 = max(0, min(width, int(x1)))
    y0 = max(0, int(y0))
    y1 = max(y0, int(y1))
    run = bytes(color) * max(0, x1 - x0)

    if not run:
        return

    stride = width * 3
    max_y = len(pixels) // stride
    y1 = min(y1, max_y)
    for y in range(y0, y1):
        start = y * stride + x0 * 3
        pixels[start:start + len(run)] = run


def _text_width(text: str, scale: int) -> int:
    return max(0, len(text) * 6 * scale - scale)


def _draw_text(
    pixels: bytearray,
    width: int,
    x: int,
    y: int,
    text: str,
    scale: int,
    color: tuple[int, int, int],
) -> None:
    if scale <= 0:
        return
    for ch in text.upper():
        glyph = _FONT.get(ch, _FONT[" "])

        for row, bits in enumerate(glyph):
            for col, bit in enumerate(bits):
                if bit == "1":
                    _fill_rect(
                        pixels,
                        width,
                        x + col * scale,
                        y + row * scale,
                        x + (col + 1) * scale,
                        y + (row + 1) * scale,
                        color,
                    )

        x += 6 * scale


def _png_chunk(tag: bytes, data: bytes) -> bytes:
    return (
        struct.pack(">I", len(data))
        + tag
        + data
        + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    )


def _encode_png(width: int, height: int, pixels: bytearray) -> bytes:
    stride = width * 3
    raw = bytearray()

    for y in range(height):
        raw.append(0)
        raw.extend(pixels[y * stride:(y + 1) * stride])

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)

    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", header)
        + _png_chunk(b"IDAT", zlib.compress(bytes(raw), 9))
        + _png_chunk(b"IEND", b"")
    )


# ---- Bubble map rendering (pure standard library PNG) ----

def _paint_span(
    pixels: bytearray,
    width: int,
    y: int,
    xa: float,
    xb: float,
    color: tuple[int, int, int],
    alpha: float = 1.0,
) -> None:
    if xb <= xa or alpha <= 0.0:
        return

    x_start = max(0, int(math.floor(xa)))
    x_end = min(width, int(math.ceil(xb)))

    if x_end <= x_start:
        return

    row = y * width * 3
    cr, cg, cb = color

    for x in range(x_start, x_end):
        cov = min(x + 1.0, xb) - max(float(x), xa)

        if cov <= 0.0:
            continue

        a = cov * alpha

        if a <= 0.0:
            continue

        pos = row + x * 3

        if a >= 0.996:
            pixels[pos] = cr
            pixels[pos + 1] = cg
            pixels[pos + 2] = cb
        else:
            ia = 1.0 - a
            pixels[pos] = int(pixels[pos] * ia + cr * a)
            pixels[pos + 1] = int(pixels[pos + 1] * ia + cg * a)
            pixels[pos + 2] = int(pixels[pos + 2] * ia + cb * a)


def _fill_disc(
    pixels: bytearray,
    width: int,
    height: int,
    cx: float,
    cy: float,
    r: float,
    top: tuple[int, int, int],
    bottom: tuple[int, int, int],
) -> None:
    if r <= 0:
        return

    y0 = max(0, int(math.floor(cy - r)))
    y1 = min(height - 1, int(math.ceil(cy + r)))
    span = 2.0 * r

    for y in range(y0, y1 + 1):
        dy = y + 0.5 - cy
        d2 = r * r - dy * dy

        if d2 <= 0.0:
            continue

        hw = math.sqrt(d2)
        f = (dy + r) / span
        f = 0.0 if f < 0.0 else (1.0 if f > 1.0 else f)
        color = (
            int(top[0] + (bottom[0] - top[0]) * f),
            int(top[1] + (bottom[1] - top[1]) * f),
            int(top[2] + (bottom[2] - top[2]) * f),
        )
        xa = cx - hw
        xb = cx + hw
        full0 = max(0, int(math.ceil(xa)))
        full1 = min(width, int(math.floor(xb)))

        if full1 > full0:
            row = y * width * 3
            pixels[row + full0 * 3: row + full1 * 3] = (
                bytes(color) * (full1 - full0)
            )
            if full0 > xa:
                _paint_span(pixels, width, y, xa, float(full0), color)
            if full1 < xb:
                _paint_span(pixels, width, y, float(full1), xb, color)
        else:
            _paint_span(pixels, width, y, xa, xb, color)


def _draw_glow(
    pixels: bytearray,
    width: int,
    height: int,
    cx: float,
    cy: float,
    r: float,
    glow: float,
    color: tuple[int, int, int],
    a_max: float = 0.42,
) -> None:
    ro = r + glow
    y0 = max(0, int(math.floor(cy - ro)))
    y1 = min(height - 1, int(math.ceil(cy + ro)))
    cr, cg, cb = color

    for y in range(y0, y1 + 1):
        dy = y + 0.5 - cy
        do2 = ro * ro - dy * dy

        if do2 <= 0.0:
            continue

        hwo = math.sqrt(do2)
        di2 = r * r - dy * dy
        hwi = math.sqrt(di2) if di2 > 0.0 else 0.0
        xa = max(0, int(math.floor(cx - hwo)))
        xb = min(width, int(math.ceil(cx + hwo)))
        row = y * width * 3

        for x in range(xa, xb):
            if x + 0.5 >= cx - hwi and x + 0.5 <= cx + hwi:
                continue

            d = math.hypot(x + 0.5 - cx, dy)

            if d <= r or d >= ro:
                continue

            f = 1.0 - (d - r) / glow
            a = a_max * f * f

            if a <= 0.004:
                continue

            pos = row + x * 3
            ia = 1.0 - a
            pixels[pos] = int(pixels[pos] * ia + cr * a)
            pixels[pos + 1] = int(pixels[pos + 1] * ia + cg * a)
            pixels[pos + 2] = int(pixels[pos + 2] * ia + cb * a)


def _bubble_colors(
    pct: float,
) -> tuple[tuple[int, int, int], tuple[int, int, int], tuple[int, int, int]]:
    if pct == 0.0:
        return ((142, 152, 168), (48, 54, 66), (28, 32, 42))

    t = min(abs(pct), 8.0) / 8.0

    if pct > 0:
        rim = (int(50 + 50 * t), int(204 + 40 * t), int(98 + 30 * t))
        top = (int(22 + 30 * t), int(80 + 90 * t), int(46 + 44 * t))
        bottom = (int(12 + 14 * t), int(36 + 30 * t), int(21 + 16 * t))
    else:
        rim = (int(240), int(66 + 10 * t), int(76 + 10 * t))
        top = (int(86 + 50 * t), int(22 + 14 * t), int(32 + 14 * t))
        bottom = (int(38 + 16 * t), int(14 + 6 * t), int(22 + 8 * t))

    return rim, top, bottom


def _fit_text_scale(text: str, max_width: float, max_height: float) -> int:
    mw = max(1, len(text) * 6 - 1)
    return int(min(max_width / mw, max_height / 7.0))


def _pack_bubbles(
    sizes: list[float],
    width: int,
    height: int,
    margin: float,
    gap: float,
) -> list[tuple[float, float, float] | None]:
    cx0 = width / 2.0
    cy0 = height / 2.0
    placed: list[tuple[float, float, float]] = []
    result: list[tuple[float, float, float] | None] = [None] * len(sizes)
    order = sorted(range(len(sizes)), key=lambda i: -sizes[i])

    for idx in order:
        rr = sizes[idx]

        for _attempt in range(4):
            best_score: float | None = None
            best_pos: tuple[float, float] | None = None

            if not placed:
                if (
                    rr <= width / 2.0 - margin
                    and rr <= height / 2.0 - margin
                ):
                    best_pos = (cx0, cy0)
                    best_score = 0.0
            else:
                for px, py, pr in placed:
                    d = pr + rr + gap

                    for k in range(40):
                        ang = k * (2.0 * math.pi / 40.0)
                        x = px + d * math.cos(ang)
                        y = py + d * math.sin(ang)

                        if (
                            x - rr < margin
                            or x + rr > width - margin
                            or y - rr < margin
                            or y + rr > height - margin
                        ):
                            continue

                        ok = True

                        for qx, qy, qr in placed:
                            if (
                                (x - qx) ** 2 + (y - qy) ** 2
                                < (rr + qr + gap) ** 2
                            ):
                                ok = False
                                break

                        if not ok:
                            continue

                        score = (x - cx0) ** 2 + (y - cy0) ** 2

                        if best_score is None or score < best_score:
                            best_score = score
                            best_pos = (x, y)

            if best_pos is not None:
                result[idx] = (best_pos[0], best_pos[1], rr)
                placed.append((best_pos[0], best_pos[1], rr))
                break

            rr *= 0.85

    return result


def build_heatmap_png(coins: list[dict]) -> bytes:
    """Render a branded, high-contrast 24-hour market bubble map (pure stdlib)."""
    width, height = 1080, 1460
    header_h, footer_h = 178, 112
    map_h = height - header_h - footer_h
    margin, gap, glow = 30.0, 7.0, 11.0

    ordered = [
        c for c in (coins or [])
        if isinstance(c, dict) and str(c.get("symbol") or "").strip()
    ]

    def cap_of(coin: dict) -> float:
        cap = _finite_float(coin.get("market_cap"), 0.0) or 0.0
        return max(0.0, cap)

    ordered.sort(key=cap_of, reverse=True)
    ordered = ordered[:60]

    # Premium dark gradient background.
    pixels = bytearray(width * height * 3)
    top_bg, bot_bg = (13, 19, 32), (5, 8, 15)
    for y in range(height):
        f = y / max(1, height - 1)
        color = bytes((
            int(top_bg[0] + (bot_bg[0] - top_bg[0]) * f),
            int(top_bg[1] + (bot_bg[1] - top_bg[1]) * f),
            int(top_bg[2] + (bot_bg[2] - top_bg[2]) * f),
        ))
        row = y * width * 3
        pixels[row:row + width * 3] = color * width

    # Header accent and subtle panel separators.
    _fill_rect(pixels, width, 0, 0, width, 7, (37, 210, 143))
    _fill_rect(pixels, width, 42, 166, width - 42, 168, (37, 48, 66))
    _draw_text(pixels, width, 54, 34, "CRYPTOGRAPH", 6, (233, 241, 250))
    _draw_text(pixels, width, 56, 88, "MARKET PULSE", 5, (91, 226, 171))
    subtitle = f"24H PERFORMANCE  /  TOP {len(ordered):02d} ASSETS"
    _draw_text(pixels, width, 58, 135, subtitle, 2, (142, 157, 178))

    stamp = now_tehran().strftime("%Y-%m-%d  %H:%M")
    stamp_w = _text_width(stamp, 3)
    _draw_text(
        pixels, width, width - stamp_w - 56, 48,
        stamp, 3, (183, 197, 216),
    )
    _draw_text(
        pixels, width, width - 56 - _text_width("TEHRAN TIME", 2), 83,
        "TEHRAN TIME", 2, (104, 121, 145),
    )

    if ordered:
        caps = []
        for coin in ordered:
            try:
                cap = float(coin.get("market_cap") or 0)
                caps.append(max(1.0, cap if math.isfinite(cap) else 1.0))
            except (TypeError, ValueError):
                caps.append(1.0)

        # Circle area remains proportional to market cap, but the maximum radius
        # is constrained to prevent BTC/ETH from overwhelming the whole canvas.
        weights = [math.sqrt(cap) for cap in caps]
        area = (width - 2 * margin) * (map_h - 2 * margin)
        target_area = area * 0.66
        sum_w2 = sum(w * w for w in weights) or 1.0
        k = math.sqrt(target_area / (math.pi * sum_w2))
        max_radius = min(285.0, map_h * 0.31)
        sizes = [min(max_radius, max(22.0, k * w)) for w in weights]
        layout = _pack_bubbles(sizes, width, map_h, margin, gap)

        placed = [p for p in layout if p is not None]
        if placed:
            min_x = min(p[0] - p[2] for p in placed)
            max_x = max(p[0] + p[2] for p in placed)
            min_y = min(p[1] - p[2] for p in placed)
            max_y = max(p[1] + p[2] for p in placed)
            dx = (width - (min_x + max_x)) / 2.0
            dy = (map_h - (min_y + max_y)) / 2.0
            layout = [
                None if p is None else (p[0] + dx, p[1] + dy, p[2])
                for p in layout
            ]

        for coin, spot in zip(ordered, layout):
            if spot is None:
                continue
            cx, cy, radius = spot
            cy += header_h
            try:
                pct = float(coin.get("pct") or 0.0)
                if not math.isfinite(pct):
                    pct = 0.0
            except (TypeError, ValueError):
                pct = 0.0

            if abs(pct) < 0.05:
                pct = 0.0
            rim, top, bottom = _bubble_colors(pct)
            rim_w = max(2.0, radius * 0.045)
            _draw_glow(pixels, width, height, cx, cy, radius, glow, rim)
            _fill_disc(pixels, width, height, cx, cy, radius, rim, rim)
            _fill_disc(pixels, width, height, cx, cy, radius - rim_w, top, bottom)

            symbol = re.sub(
                r"[^A-Z0-9]", "", str(coin.get("symbol") or "").upper()
            )[:5]
            if not symbol or radius < 22:
                continue

            sign = "+" if pct >= 0 else "-"
            change_text = f"{sign}{abs(pct):.1f}%"
            s_sym = _fit_text_scale(symbol, radius * 1.66, radius * 0.48)
            s_pct = max(1, int(s_sym * 0.58))
            if s_sym < 1:
                continue

            sym_w = (len(symbol) * 6 - 1) * s_sym
            sym_h = 7 * s_sym
            if s_pct >= 1 and radius >= 30:
                pct_w = (len(change_text) * 6 - 1) * s_pct
                pct_h = 7 * s_pct
                gap_y = max(2, int(radius * 0.055))
                total_h = sym_h + gap_y + pct_h
                top_y = int(round(cy - total_h / 2.0))
                _draw_text(
                    pixels, width, int(round(cx - sym_w / 2.0)), top_y,
                    symbol, s_sym, (250, 253, 255),
                )
                _draw_text(
                    pixels, width, int(round(cx - pct_w / 2.0)),
                    top_y + sym_h + gap_y, change_text, s_pct,
                    (226, 235, 245),
                )
            else:
                _draw_text(
                    pixels, width, int(round(cx - sym_w / 2.0)),
                    int(round(cy - sym_h / 2.0)), symbol, s_sym,
                    (250, 253, 255),
                )

    # Footer legend: consistent green / red / neutral semantics.
    footer_y = height - footer_h
    _fill_rect(pixels, width, 42, footer_y + 2, width - 42, footer_y + 4, (37, 48, 66))
    legend_y = footer_y + 40
    dot_r = 8
    for x, color, label in (
        (66, (55, 220, 128), "UP"),
        (230, (248, 75, 91), "DOWN"),
        (444, (145, 158, 178), "FLAT"),
    ):
        _fill_disc(pixels, width, height, x + dot_r, legend_y + 3, dot_r, color, color)
        _draw_text(pixels, width, x + 30, legend_y - 4, label, 3, (190, 202, 220))

    footer_note = "SOURCE: COINGECKO  |  24H PRICE CHANGE"
    _draw_text(
        pixels, width, width - _text_width(footer_note, 2) - 54,
        footer_y + 44, footer_note, 2, (105, 122, 146),
    )
    return _encode_png(width, height, pixels)


def build_heatmap_caption(coins: list[dict]) -> str:
    change: float | None = None
    market_cap: float | None = None

    try:
        data = coingecko_global()
        market_cap = _finite_float((data.get("total_market_cap") or {}).get("usd"))
        change = _finite_float(data.get("market_cap_change_percentage_24h_usd"))
    except Exception as e:
        log.warning("CoinGecko global failed for heatmap: %s", e)

    if change is None:
        changes = [
            _finite_float(c.get("pct"), 0.0) or 0.0
            for c in coins if isinstance(c, dict)
        ]
        change = sum(changes) / max(1, len(changes))

    if change > 0.15:
        icon = "🟢"
    elif change < -0.15:
        icon = "🔴"
    else:
        icon = "➖"

    sign = "+" if change > 0 else ""
    change_fa = fa_digits(f"{sign}{change:.2f}").replace(".", "٫")

    lines = [f"{RLM}<b>هیت مپ بازار کریپتو | ۲۴ ساعته</b>"]

    if market_cap is not None:
        lines.append(
            f"{RLM}{icon} ارزش کل بازار: "
            f"<b>{usd_compact(market_cap)}</b> ({change_fa}٪)"
        )
    else:
        lines.append(
            f"{RLM}{icon} میانگین تغییر ۲۴ ساعته: <b>{change_fa}٪</b>"
        )

    return "\n".join(lines)


def send_telegram_photo_bytes(
    token: str,
    chat_id: str,
    filename: str,
    png: bytes,
    caption: str,
) -> None:
    """Upload a PNG to Telegram with retries and proper 429 handling."""
    if not token or not chat_id:
        raise ValueError("Telegram token and chat ID are required")
    if not isinstance(png, (bytes, bytearray)) or not png.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("The heatmap payload is not a valid PNG")
    if len(png) > 10 * 1024 * 1024:
        raise ValueError("Telegram photo upload exceeds the 10 MB limit")

    boundary = "----CryptoGraph" + secrets.token_hex(16)
    safe_filename = re.sub(r"[^A-Za-z0-9_.-]", "_", filename or "heatmap.png")
    chunks: list[bytes] = []

    for name, value in (
        ("chat_id", chat_id),
        ("caption", caption),
        ("parse_mode", "HTML"),
    ):
        chunks.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                f"{value}\r\n"
            ).encode("utf-8")
        )

    chunks.extend([
        (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="photo"; filename="{safe_filename}"\r\n'
            "Content-Type: image/png\r\n\r\n"
        ).encode("utf-8"),
        bytes(png),
        f"\r\n--{boundary}--\r\n".encode("utf-8"),
    ])
    body = b"".join(chunks)
    url = f"https://api.telegram.org/bot{token}/sendPhoto"
    last_error: Exception | None = None

    for attempt in range(4):
        req = urllib.request.Request(
            url,
            data=body,
            headers={
                "User-Agent": UA,
                "Content-Type": f"multipart/form-data; boundary={boundary}",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=60) as response:
                raw = response.read().decode("utf-8", "replace")
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise RuntimeError("Telegram returned an invalid upload response")
            if data.get("ok"):
                return
            if data.get("error_code") == 429:
                wait = _tg_rate_limit_wait(data)
                last_error = RuntimeError("Telegram photo upload rate limited")
                if attempt < 3:
                    log.warning("Telegram photo rate limit; waiting %s seconds", wait)
                    time.sleep(wait)
                    continue
                break
            raise RuntimeError(f"Telegram photo error: {data.get('description', raw[:200])}")

        except urllib.error.HTTPError as exc:
            error_body = exc.read().decode("utf-8", "replace")
            try:
                data = json.loads(error_body)
                if not isinstance(data, dict):
                    data = {}
            except (TypeError, ValueError):
                data = {}
            if exc.code == 429 or data.get("error_code") == 429:
                wait = _tg_rate_limit_wait(data)
                last_error = RuntimeError("Telegram photo upload rate limited")
                if attempt < 3:
                    log.warning("Telegram photo rate limit; waiting %s seconds", wait)
                    time.sleep(wait)
                    continue
                break
            if 400 <= exc.code < 500:
                raise PermanentHTTPError(
                    f"Telegram photo HTTP {exc.code}: {error_body[:200]}"
                ) from exc
            last_error = exc
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
            last_error = exc

        if attempt < 3:
            time.sleep(2 * (attempt + 1))

    raise RuntimeError(f"Telegram photo upload failed: {last_error}")


def send_heatmap(
    token: str | None,
    chat_id: str | None,
    dry_run: bool = False,
) -> int:
    try:
        coins = fetch_market_coins()
    except Exception as e:
        log.warning("Market coins request failed: %s", e)
        return 0

    if len(coins) < 3:
        log.warning("Not enough market data for heatmap")
        return 0

    png = build_heatmap_png(coins)
    caption = build_heatmap_caption(coins)

    if dry_run:
        HEATMAP_FILE.write_bytes(png)
        print("=" * 50)
        print(caption)
        log.info("Heatmap saved to %s", HEATMAP_FILE)
        return 1

    send_telegram_photo_bytes(
        token,  # type: ignore[arg-type]
        chat_id,  # type: ignore[arg-type]
        "heatmap.png",
        png,
        caption,
    )

    log.info("Market heatmap sent")
    return 1


# ============================================================
# DAILY DIGEST
# ============================================================

def send_digest(
    token: str | None,
    chat_id: str | None,
    dry_run: bool = False,
    force: bool = False,
) -> int:

    daily = load_daily()

    if daily.get("date") != today_str():
        return 0

    if (
        not force
        and daily.get("digest_sent") == today_str()
    ):
        return 0

    stored_items = daily.get("items")
    if not isinstance(stored_items, list):
        stored_items = []
    items = [item for item in stored_items if isinstance(item, dict)][-5:]

    if not items:
        return 0

    esc = html.escape

    lines = [
        f"{RLM}🗞 <b>خلاصه خبرهای مهم امروز</b>",
        f"{RLM}🗞 <b>Today's Crypto News Digest</b>",
        f"{RLM}📅 <i>{fa_digits(today_str())}</i>",
        f"{RLM}━━━━━━━━━━━━━━━━━━",
    ]

    for index, item in enumerate(items, start=1):
        title = normalize_persian(
            item.get("title") or ""
        )

        title = trim_text(title, 100)

        lines.append(
            f'{RLM}🔹 {fa_digits(str(index))}. '
            f'<a href="{esc(str(item.get("link") or ""), quote=True)}">'
            f'<b>{esc(title)}</b></a>'
        )

    lines.append(f"{RLM}━━━━━━━━━━━━━━━━━━")
    lines.append(
        f'{RLM}📡 <a href="{CHANNEL_URL}">@{CHANNEL_HANDLE}</a>'
    )

    body = "\n\n".join(lines)

    if dry_run:
        print("=" * 50)
        print(body)
    else:
        send_telegram(
            token,  # type: ignore[arg-type]
            chat_id,  # type: ignore[arg-type]
            body,
        )

    if not dry_run:
        daily["digest_sent"] = today_str()
        save_daily(daily)

    log.info("Daily digest sent: %d items", len(items))

    return 1


def send_prices(
    token: str | None,
    chat_id: str | None,
    dry_run: bool = False,
) -> int:

    message = build_prices_message()

    if not message:
        log.info("No price data available")
        return 0

    if dry_run:
        print("=" * 50)
        print(message)
    else:
        send_telegram(
            token,  # type: ignore[arg-type]
            chat_id,  # type: ignore[arg-type]
            message,
        )

    log.info("Market prices sent")

    try:
        send_heatmap(token, chat_id, dry_run)
    except Exception:
        log.exception("Market heatmap failed")

    return 1


# ============================================================
# MAIN NEWS PROCESSING
# ============================================================

def run_once(
    token: str | None,
    chat_id: str | None,
    dry_run: bool = False,
    limit: int | None = None,
    newest: bool = True,
) -> int:

    seen = load_seen()
    items = fetch_items()

    # RSS providers do not guarantee item order. Sort by parsed publication time.
    # Unknown dates (timestamp 0) remain after dated items in either direction.
    dated = [item for item in items if item.get("published_ts", 0) > 0]
    undated = [item for item in items if not item.get("published_ts", 0)]
    dated.sort(key=lambda item: item["published_ts"], reverse=newest)
    items = dated + undated

    fresh = [
        item
        for item in items
        if item["link"] not in seen
    ]

    # Publish only stories that pass the importance threshold.
    # Low-scoring items are marked seen to avoid reconsidering them every cycle.
    important = []
    filtered = 0
    for item in fresh:
        score = importance(item)
        if score >= IMPORTANT_MIN_SCORE:
            important.append(item)
        else:
            filtered += 1
            if not dry_run:
                seen[item["link"]] = time.time()

    if filtered:
        log.info("Filtered %d low-importance item(s)", filtered)
        if not dry_run:
            save_seen(seen)

    fresh = important

    if not fresh:
        log.info("No new news")
        return 0

    # Do not mark items beyond the posting limit as seen.
    # They will remain available for the next run.
    cap = limit if limit is not None else MAX_PER_RUN
    cap = max(1, cap)

    titles = load_titles()
    daily = load_daily()

    if daily.get("date") != today_str():
        daily = {
            "date": today_str(),
            "digest_sent": "",
            "items": [],
        }

    if not isinstance(daily.get("items"), list):
        daily["items"] = []

    posted = 0

    # Walk through all fresh items until the per-run cap is reached.
    # A failing item must not block the items after it.
    for index, item in enumerate(fresh):
        if posted >= cap:
            break

        if len(daily.get("items", [])) >= DAILY_MAX:
            log.info("Daily post limit reached")
            break

        tokens = title_tokens(item["title"])

        if is_duplicate(tokens, titles):
            log.info(
                "Duplicate skipped: %s",
                item["title"][:80],
            )

            # Mark duplicate as seen so it is not checked repeatedly.
            seen[item["link"]] = time.time()
            if not dry_run:
                save_seen(seen)
            continue

        # Use the publisher's own article image when the RSS feed omits one.
        if not item.get("image") and not dry_run:
            item["image"] = article_page_image(item["link"])

        try:
            message = build_message(
                item,
                dry_run=dry_run,
            )

        except Exception as e:
            log.error(
                "Message build failed for %s: %s",
                item["title"][:70],
                e,
            )
            # Do not mark failed translations as seen.
            continue

        if dry_run:
            print("=" * 60)
            print(message)

        else:
            try:
                if item.get("image"):
                    try:
                        send_telegram_photo(
                            token,  # type: ignore[arg-type]
                            chat_id,  # type: ignore[arg-type]
                            item["image"],
                            message,
                        )

                    except Exception as photo_error:
                        log.warning(
                            "Photo send failed; trying text: %s",
                            photo_error,
                        )

                        send_telegram(
                            token,  # type: ignore[arg-type]
                            chat_id,  # type: ignore[arg-type]
                            message,
                        )

                else:
                    send_telegram(
                        token,  # type: ignore[arg-type]
                        chat_id,  # type: ignore[arg-type]
                        message,
                    )

            except Exception as e:
                log.error(
                    "Telegram send failed for %s: %s",
                    item["title"][:70],
                    e,
                )

                # Failed messages are not marked as seen.
                continue

        seen[item["link"]] = time.time()
        if not dry_run:
            save_seen(seen)

        if tokens:
            titles.append(" ".join(sorted(tokens)))
            if not dry_run:
                save_titles(titles)

        daily.setdefault("items", []).append({
            "title": item.get("_title_fa", item["title"]),
            "link": item["link"],
        })

        daily["items"] = daily["items"][-30:]

        if not dry_run:
            save_daily(daily)

        posted += 1

        log.info(
            "Published: %s | importance=%d",
            item.get("_title_fa", item["title"])[:90],
            importance(item),
        )

        if (
            not dry_run
            and posted < cap
            and index + 1 < len(fresh)
        ):
            time.sleep(max(0, POST_DELAY))

    log.info("Published %d news item(s)", posted)

    return posted


# ============================================================
# SOURCE DIAGNOSTICS
# ============================================================

def check_sources() -> int:
    total = 0
    failed = 0

    print("\nCryptoGraph RSS/Atom source check\n")

    for name, url in SOURCES:
        try:
            raw = http_get(
                url,
                timeout=25,
                retries=2,
            )

            root = ET.fromstring(raw)

            items = parse_feed(root, name)

            print(
                f"OK   {name:20s} "
                f"{len(items):4d} items"
            )

            total += len(items)

        except Exception as e:
            failed += 1
            print(f"FAIL {name:20s} {e}")

    print("\n--------------------------------")
    print(f"Total news: {total}")
    print(f"Failed sources: {failed}")

    return 0 if total else 1


# ============================================================
# SIGNALS AND LOGGING
# ============================================================

_STOP = False


def _install_signals() -> None:
    def handler(signum, _frame):
        global _STOP

        log.info(
            "Received signal %s. Stopping...",
            signum,
        )

        _STOP = True

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, handler)
        except (ValueError, OSError):
            pass


def _setup_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format=(
            "%(asctime)s %(levelname)s "
            "%(name)s: %(message)s"
        ),
        datefmt="%Y-%m-%d %H:%M:%S",
    )


# ============================================================
# COMMAND LINE
# ============================================================

def main(argv: list[str] | None = None) -> int:

    parser = argparse.ArgumentParser(
        description="CryptoGraph bilingual Telegram news bot"
    )

    parser.add_argument(
        "--once",
        action="store_true",
        help="Run once and exit",
    )

    parser.add_argument(
        "--loop",
        action="store_true",
        help="Run continuously",
    )

    parser.add_argument(
        "--interval",
        type=int,
        default=30,
        help="Minutes between checks when --loop is enabled (default: 30)",
    )

    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview output locally without sending Telegram messages or changing seen-state",
    )

    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Maximum posts per run",
    )

    sort_group = parser.add_mutually_exclusive_group()

    sort_group.add_argument(
        "--oldest-first",
        action="store_true",
        help="Publish oldest news first",
    )

    sort_group.add_argument(
        "--newest-first",
        action="store_true",
        help="Publish newest news first",
    )

    parser.add_argument(
        "--digest",
        action="store_true",
        help="Send daily digest now",
    )

    parser.add_argument(
        "--prices",
        action="store_true",
        help="Send market prices now",
    )

    parser.add_argument(
        "--check-sources",
        action="store_true",
        help="Check RSS and Atom feeds",
    )

    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
    )

    args = parser.parse_args(argv)

    _setup_logging(args.verbose)

    if args.interval < 1:
        log.error("--interval must be at least 1 minute")
        return 1

    if args.limit is not None and args.limit < 1:
        log.error("--limit must be at least 1")
        return 1

    if args.check_sources:
        return check_sources()

    token = TELEGRAM_TOKEN
    chat_id = TELEGRAM_CHAT_ID

    if not args.dry_run and (not token or not chat_id):
        log.error(
            "Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHANNEL_ID first"
        )
        return 1

    if args.prices:
        try:
            send_prices(
                token,
                chat_id,
                args.dry_run,
            )
            return 0
        except Exception:
            log.exception("Price publishing failed")
            return 1

    if args.digest:
        try:
            send_digest(
                token,
                chat_id,
                args.dry_run,
                force=True,
            )
            return 0
        except Exception:
            log.exception("Digest publishing failed")
            return 1

    newest = not args.oldest_first

    if args.loop and not args.once:
        _install_signals()

        log.info("CryptoGraph bot started")
        log.info("Channel: @%s", CHANNEL_HANDLE)
        log.info("Sources: %d", len(SOURCES))
        log.info("Interval: %d minutes", args.interval)
        log.info("Maximum posts per run: %s", args.limit or MAX_PER_RUN)
        log.info("Daily publishing cap: %s", DAILY_MAX)
        log.info("Minimum importance score: %s", IMPORTANT_MIN_SCORE)
        log.info("Pacing: at most one post every %d minutes by default", args.interval)

        while not _STOP:
            try:
                run_once(
                    token,
                    chat_id,
                    args.dry_run,
                    args.limit,
                    newest,
                )

            except Exception:
                log.exception("News processing failed")

            try:
                if digest_due():
                    send_digest(
                        token,
                        chat_id,
                        args.dry_run,
                    )

            except Exception:
                log.exception("Daily digest failed")

            if _STOP:
                break

            for _ in range(args.interval * 60):
                if _STOP:
                    break

                time.sleep(1)

        log.info("CryptoGraph stopped")

    else:
        try:
            run_once(
                token,
                chat_id,
                args.dry_run,
                args.limit,
                newest,
            )

            if digest_due():
                send_digest(
                    token,
                    chat_id,
                    args.dry_run,
                )

        except Exception:
            log.exception("Run failed")
            return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
