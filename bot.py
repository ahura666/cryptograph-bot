#!/usr/bin/env python3
"""Crypto RSS -> Persian -> Telegram channel bot (stdlib only)."""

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

log = logging.getLogger("crypto-bot")

CHANNEL_HANDLE = "CryptoGraphMedia"
CHANNEL_URL = f"https://t.me/{CHANNEL_HANDLE}"
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()

SOURCES = [
    ("کوین تلگراف", "https://cointelegraph.com/rss"),
    ("دیکریپت", "https://decrypt.co/feed"),
    ("باین کریپتو", "https://beincrypto.com/feed/"),
    ("د بلاک", "https://www.theblock.co/rss.xml"),
]

BASE_DIR = Path(__file__).resolve().parent
SEEN_FILE = BASE_DIR / "seen.json"
TITLES_FILE = BASE_DIR / "seen_titles.json"
DAILY_FILE = BASE_DIR / "daily.json"
LOCK_FILE = BASE_DIR / "bot.lock"

DIGEST_HOUR = int(os.environ.get("DIGEST_HOUR", "21"))
DAILY_MAX = int(os.environ.get("DAILY_MAX", "15"))
MAX_PER_RUN = int(os.environ.get("MAX_PER_RUN", "1"))
POST_DELAY = int(os.environ.get("POST_DELAY", "60"))
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120 Safari/537.36")

PHOTO_CAPTION_LIMIT = 950
TEXT_LIMIT = 4000
FA_DIGITS_TABLE = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")
BIDI_RE = re.compile(r"[\u200e\u200f\u202a-\u202e\u2066-\u2069]")
RLM = "\u200f"
LRI = "\u2066"
PDI = "\u2069"
CONTENT_NS = "{http://purl.org/rss/1.0/modules/content/}encoded"
MEDIA_NS = "{http://search.yahoo.com/mrss/}"


def now_tehran() -> datetime:
    return datetime.now(tz=TEHRAN_TZ)


def today_str() -> str:
    return now_tehran().strftime("%Y-%m-%d")


def digest_due() -> bool:
    return now_tehran().hour >= DIGEST_HOUR


def atomic_write_json(path: Path, data) -> None:
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def load_json(path: Path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default
    except Exception as e:
        log.warning("failed to read %s: %s", path.name, e)
        return default


class PermanentHTTPError(RuntimeError):
    pass


def http_get(url: str, params: dict | None = None, timeout: int = 25,
             retries: int = 3, backoff: float = 2.0) -> bytes:
    if params:
        url = url + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    last: Exception | None = None
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if 400 <= e.code < 500 and e.code != 429:
                raise PermanentHTTPError(f"HTTP {e.code} for {url}") from e
            last = e
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last = e
        if attempt + 1 < retries:
            time.sleep(backoff * (attempt + 1))
    assert last is not None
    raise last


def http_post_json(url: str, payload: dict, timeout: int = 30) -> dict:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={"User-Agent": UA, "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def _tg_call(method: str, token: str, payload: dict,
             timeout: int = 25, retries: int = 4) -> dict:
    url = f"https://api.telegram.org/bot{token}/{method}"
    body = urllib.parse.urlencode(payload).encode()
    headers = {"User-Agent": UA, "Content-Type": "application/x-www-form-urlencoded"}
    req = urllib.request.Request(url, data=body, headers=headers)
    last: Exception | None = None
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read().decode("utf-8", "replace")
            data = json.loads(raw)
            if data.get("ok"):
                return data
            if data.get("error_code") == 429:
                wait = int(data.get("parameters", {}).get("retry_after", 5)) + 1
                time.sleep(wait)
                continue
            raise RuntimeError(f"Telegram error: {data.get('description', raw[:200])}")
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", "replace")
            if e.code == 429:
                try:
                    data = json.loads(err_body)
                    wait = int(data.get("parameters", {}).get("retry_after", 5)) + 1
                    time.sleep(wait)
                    continue
                except Exception:
                    pass
            if 400 <= e.code < 500:
                raise PermanentHTTPError(f"Telegram HTTP {e.code}: {err_body[:200]}") from e
            last = e
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last = e
        if attempt + 1 < retries:
            time.sleep(2 * (attempt + 1))
    assert last is not None
    raise last


def load_seen() -> dict[str, float]:
    data = load_json(SEEN_FILE, {})
    if isinstance(data, dict):
        return {str(k): float(v) for k, v in data.items()}
    if isinstance(data, list):
        now = time.time()
        return {str(x): now for x in data}
    return {}


def save_seen(seen: dict[str, float]) -> None:
    if len(seen) > 3000:
        seen = dict(sorted(seen.items(), key=lambda kv: kv[1])[-3000:])
    atomic_write_json(SEEN_FILE, seen)


def load_titles() -> list[str]:
    data = load_json(TITLES_FILE, [])
    return list(data) if isinstance(data, list) else []


def save_titles(titles: list[str]) -> None:
    atomic_write_json(TITLES_FILE, titles[-300:])


def load_daily() -> dict:
    data = load_json(DAILY_FILE, {})
    return data if isinstance(data, dict) else {}


def save_daily(data: dict) -> None:
    atomic_write_json(DAILY_FILE, data)


def clean(text: str | None) -> str:
    text = re.sub(r"<[^>]+>", " ", text or "")
    text = html.unescape(text)
    return " ".join(text.split())


def fa_digits(text: str) -> str:
    return (text or "").translate(FA_DIGITS_TABLE)


LATIN_PHRASE_RE = re.compile(
    r"(?<![A-Za-z0-9])"
    r"(?:[\$€£]\d[\d.,]*|[A-Za-z][A-Za-z0-9.&+%'\-/]*)"
    r"(?:[ \t]+(?:[\$€£]\d[\d.,]*|[A-Za-z][A-Za-z0-9.&+%'\-/]*))*"
)

YEAR_ORDER = re.compile(
    r"(سال|ماه|هفته|روز|فصل|سه‌ماهه|دهه)"
    r"\s+(در|از|برای|به)"
    r"\s+([A-Za-z][A-Za-z0-9.&+-]*(?:[ \t]+[A-Za-z][A-Za-z0-9.&+-]*)*)"
    r"\s+([۰-۹]{4})(?![۰-۹])"
)

MIXED_PERSIAN_PREFIX_RE = re.compile(
    r"(?<![\u0600-\u06FF])(ن?می)\s+([\u0600-\u06FF])"
)
PERSIAN_PLURAL_RE = re.compile(
    r"([\u0600-\u06FF])\s+(هایی|های|ها)(?![\u0600-\u06FF])"
)
LATIN_PLURAL_RE = re.compile(
    r"([A-Za-z0-9])\s+(هایی|های|ها)(?![\u0600-\u06FF])"
)

PERSIAN_FLUENCY_RULES = [
    (r"بیت\s+کوین", "بیت‌کوین"),
    (r"لایت\s+کوین", "لایت‌کوین"),
    (r"بلک\s+راک", "بلک‌راک"),
    (r"وال\s+استریت", "وال‌استریت"),
    (r"سرمایه\s+گذار", "سرمایه‌گذار"),
    (r"رمز\s+نگاری", "رمزنگاری"),
    (r"راه\s+اندازی", "راه‌اندازی"),
    (r"خروجی\s+خالص", "خروج خالص سرمایه"),
    (r"ورودی\s+خالص", "ورود خالص سرمایه"),
    (r"ETFهای\s+بیت‌کوین\s+نقطه‌ای", "ETFهای اسپات بیت‌کوین"),
    (r"بیت‌کوین\s+نقطه‌ای", "بیت‌کوین اسپات"),
    (r"ETF\s+نقطه‌ای", "ETF اسپات"),
    (r"نقطه‌ای\s+ETF", "ETF اسپات"),
    (r"پرونده\s+موافق\s+و\s+مخالف", "موافقان و مخالفان"),
    (r"موارد\s+موافق\s+و\s+مخالف", "موافقان و مخالفان"),
    (r"له\s+و\s+علیه", "موافقان و مخالفان"),
    (r"کاهش\s+نرخ(?!\s+بهره)", "کاهش نرخ بهره"),
    (r"افزایش\s+نرخ(?!\s+بهره)", "افزایش نرخ بهره"),
    (r"افزایش\s+رشد\s+فدرال\s+رزرو", "افزایش نرخ بهره فدرال رزرو"),
    (r"فدرال\s+رزرو\s*\(\s*فدرال\s+رزرو\s*\)", "فدرال رزرو"),
    (r"فدرال\s+رزرو\s*\(\s*فد\s*\)", "فدرال رزرو (Fed)"),
    (r"رئیس\s+سرمایه‌گذاری", "مدیر ارشد سرمایه‌گذاری"),
    (r"کاتالیزور", "محرک"),
    (r"شکار\s+سرمایه‌گذاران\s+(.+?)\s+انتظار\s+است", r"نکته مهم برای سرمایه‌گذاران \1، زمان انتظار است"),
    (r"شکار\s+برای\s+(.+?)\s+انتظار\s+است", r"نکته مهم برای \1، زمان انتظار است"),
    (r"در\s+حال\s+افزایش\s+نرخ\s+بهره\s+است", "نرخ بهره را افزایش می‌دهد"),
    (r"در\s+حال\s+کاهش\s+نرخ\s+بهره\s+است", "نرخ بهره را کاهش می‌دهد"),
    (r"\bرالی\b", "روند صعودی"),
    (r"(?:می‌تواند|می تواند)\s*\؟", "ممکن است؟"),
    (r"افزایش\s+یابد", "رشد کند"),
    (r"نرخ\s+بهره\s+بهره", "نرخ بهره"),
    (r"سرمایه\s+گذاری", "سرمایه‌گذاری"),
    (r"ایجاد\s+کرد", "فراهم کرد"),
]


def normalize_persian(text: str | None) -> str:
    text = (text or "").replace("ي", "ی").replace("ك", "ک")
    for pattern, repl in PERSIAN_FLUENCY_RULES:
        text = re.sub(pattern, repl, text)
    text = MIXED_PERSIAN_PREFIX_RE.sub(r"\1‌\2", text)
    text = PERSIAN_PLURAL_RE.sub(r"\1‌\2", text)
    text = LATIN_PLURAL_RE.sub(r"\1‌\2", text)
    text = text.replace("...", "…")
    text = text.replace(",", "،").replace(";", "؛").replace("?", "؟")
    text = re.sub(r"\s+([،؛؟!…:.])", r"\1", text)
    text = re.sub(r"([،؛؟!])(?=[\u0600-\u06FF])", r"\1 ", text)
    text = re.sub(r"\(\s+", "(", text)
    text = re.sub(r"\s+\)", ")", text)
    text = re.sub(r"[ \t]{2,}", " ", text)
    return text


def fix_year_order(text: str) -> str:
    return YEAR_ORDER.sub(
        lambda m: f"{m.group(1)} {m.group(4)} {m.group(2)} {m.group(3)}",
        text or "",
    )


def fix_mixed_rtl(text: str | None) -> str:
    text = BIDI_RE.sub("", text or "")
    text = fix_year_order(text)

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
    if len(text) <= room:
        return text
    if room <= 8:
        return ""
    cut = text[: room - 3].rstrip()
    if " " in cut:
        cut = cut[: cut.rfind(" ")]
    return cut.rstrip(" ,.;:،؛") + "…"


def _mymemory(text: str, target: str = "fa") -> str:
    out_lines: list[str] = []
    for line in text.split("\n"):
        line = line.strip()
        if not line:
            out_lines.append("")
            continue
        parts: list[str] = []
        while line:
            cut = 450
            if len(line) > cut:
                sp = line.rfind(" ", 0, cut)
                if sp > 200:
                    cut = sp
            chunk, line = line[:cut], line[cut:].strip()
            body = http_get("https://api.mymemory.translated.net/get",
                            {"q": chunk, "langpair": f"en|{target}"},
                            timeout=25, retries=2)
            data = json.loads(body.decode("utf-8"))
            t = (data.get("responseData") or {}).get("translatedText") or ""
            parts.append(html.unescape(t).strip())
            time.sleep(1)
        out_lines.append(" ".join(parts))
    return "\n".join(out_lines).strip()


def _google_gtx(text: str, target: str) -> str:
    body = http_get("https://translate.googleapis.com/translate_a/single",
                    {"client": "gtx", "sl": "en", "tl": target, "dt": "t", "q": text},
                    timeout=25, retries=1)
    data = json.loads(body.decode("utf-8"))
    return "".join(part[0] for part in data[0] if part and part[0]).strip()


def _google_dict_chrome(text: str, target: str) -> str:
    body = http_get("https://clients5.google.com/translate_a/t",
                    {"client": "dict-chrome-ex", "sl": "en", "tl": target, "q": text},
                    timeout=25, retries=1)
    data = json.loads(body.decode("utf-8"))
    if isinstance(data, list) and data:
        return (data[0] if isinstance(data[0], str) else " ".join(map(str, data))).strip()
    return ""


def translate(text: str, target: str = "fa") -> str:
    text = (text or "").strip()
    if not text:
        return ""
    for name, fn in (("gtx", _google_gtx),
                     ("dict-chrome", _google_dict_chrome),
                     ("mymemory", _mymemory)):
        try:
            out = fn(text, target)
            if out:
                return out
        except Exception as e:
            log.warning("%s translate failed: %s", name, e)
    raise RuntimeError("all translators failed")


def translate_with_gemini(en_title: str, en_desc: str) -> tuple[str, str] | None:
    if not GEMINI_API_KEY:
        return None
    prompt = (
        "You are a senior Persian financial journalist for a crypto Telegram channel. "
        "Translate and smoothly rewrite the following English crypto news into natural, fluent, "
        "journalistic Persian (فارسی روان، خبری و بدون ترجمه تحت‌اللفظی). "
        "Keep well-known crypto names/tickers like Bitcoin, Ethereum, ETF, S&P 500 in English where natural. "
        "Do NOT translate literally; make the Persian sound human and professional. "
        "Return ONLY a JSON object with keys 'title' and 'summary'.\n\n"
        f"English Title: {en_title}\n\n"
        f"English Summary: {en_desc[:700]}"
    )
    models = ["gemini-2.0-flash", "gemini-1.5-flash", "gemini-2.5-flash"]
    for model in models:
        try:
            url = (
                f"https://generativelanguage.googleapis.com/v1beta/models/"
                f"{model}:generateContent?key={GEMINI_API_KEY}"
            )
            payload = {
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {
                    "responseMimeType": "application/json",
                    "temperature": 0.3,
                },
            }
            data = http_post_json(url, payload, timeout=30)
            txt = (
                data.get("candidates", [{}])[0]
                .get("content", {})
                .get("parts", [{}])[0]
                .get("text", "")
            )
            if not txt:
                continue
            obj = json.loads(txt)
            title_fa = (obj.get("title") or "").strip()
            desc_fa = (obj.get("summary") or "").strip()
            if title_fa:
                return title_fa, desc_fa
        except Exception as e:
            log.warning("gemini (%s) failed: %s", model, e)
    return None


STOPWORDS = {
    "the", "a", "an", "of", "to", "in", "for", "on", "and", "or", "is", "are",
    "as", "at", "by", "with", "from", "after", "amid", "over", "its", "it", "this",
    "that", "says", "say", "new", "will", "has", "have", "be", "not", "but",
}


def title_tokens(title: str) -> set[str]:
    words = re.findall(r"[a-z0-9]+", (title or "").lower())
    return {w for w in words if w not in STOPWORDS and len(w) > 2}


def is_duplicate(tokens: set[str], seen_titles: list[str]) -> bool:
    if not tokens:
        return False
    for old_raw in seen_titles:
        old = set(old_raw.split())
        small = min(len(tokens), len(old))
        if small < 3:
            continue
        if len(tokens & old) / small >= 0.6:
            return True
    return False


HIGH_WORDS = {
    "sec", "etf", "etfs", "hack", "hacks", "hacked", "hacker", "hackers",
    "exploit", "exploits", "stolen", "theft", "lawsuit", "lawsuits", "court",
    "judge", "regulator", "regulators", "regulation", "regulations", "ban", "bans",
    "banned", "bankruptcy", "bankrupt", "crash", "crashes", "plunge", "plunges",
    "collapse", "collapses", "halving", "blackrock", "coinbase", "binance", "tether",
    "sanctions", "war", "trump", "iran", "fed", "fomc", "record", "all-time",
    "billion", "approval", "approved", "reserve", "treasury", "fraud", "arrested",
    "shutdown", "halts", "blocks", "warns", "warning", "emergency", "default",
}
MID_WORDS = {
    "bitcoin", "ethereum", "solana", "xrp", "rally", "surge", "million", "whale",
    "whales", "liquidation", "liquidations", "stablecoin", "stablecoins",
    "institutional", "partnership", "acquisition", "launch", "airdrop", "upgrade",
    "inflows", "outflows", "mining",
}


def importance(item: dict) -> int:
    words = set(re.findall(r"[a-z0-9-]+", (item.get("title") or "").lower()))
    score = 3 * len(words & HIGH_WORDS) + len(words & MID_WORDS)
    cats = " ".join(item.get("categories") or []).lower()
    if "breaking" in cats or "editor" in cats or "featured" in cats:
        score += 3
    return score


TGJU_URL = "https://call1.tgju.org/ajax.json"


def tgju_current() -> dict:
    data = json.loads(http_get(TGJU_URL, timeout=25, retries=2).decode("utf-8"))
    return data.get("current") or {}


def tg_value(cur: dict, key: str) -> float | None:
    v = cur.get(key) or {}
    raw = str(v.get("p") or "").replace(",", "").strip()
    try:
        return float(raw)
    except ValueError:
        return None


def tg_percent(cur: dict, key: str) -> float:
    v = cur.get(key) or {}
    try:
        return float(v.get("dp") or 0)
    except (TypeError, ValueError):
        return 0.0


def fa_num(value: float, decimals: int = 2) -> str:
    try:
        text = f"{float(value):,.{decimals}f}"
    except (TypeError, ValueError):
        return ""
    text = text.replace(",", "٬").replace(".", "٫")
    return fa_digits(text)


def fa_price(rial: float, decimals: int = 0) -> str:
    try:
        return fa_num(float(rial) / 10.0, decimals)
    except (TypeError, ValueError):
        return ""


def en_price(value: float, decimals: int = 2) -> str:
    try:
        return f"{float(value):,.{decimals}f}"
    except (TypeError, ValueError):
        return ""


def fa_change(cur: dict, key: str) -> str:
    pct = tg_percent(cur, key)
    if not pct:
        return ""
    if pct > 0:
        return f" {RLM}🟢 {LRI}▲ {fa_num(abs(pct), 1)}٪{PDI}"
    return f" {RLM}🔴 {LRI}▼ {fa_num(abs(pct), 1)}٪{PDI}"


def en_change(cur: dict, key: str) -> str:
    pct = tg_percent(cur, key)
    if pct == 0:
        return ""
    dot = "🟢" if pct > 0 else "🔴"
    sign = "+" if pct > 0 else ""
    return f" {dot} <b>{sign}{pct:.2f}%</b>"


def build_prices_message() -> str:
    try:
        cur = tgju_current()
    except Exception as e:
        log.warning("tgju failed: %s", e)
        cur = {}
    iran = [
        ("\u20bf", "بیت‌کوین", "crypto-bitcoin-irr", 0),
        ("\u039e", "اتریوم", "crypto-ethereum-irr", 0),
        ("\U0001f4b0", "تتر", "crypto-tether-irr", 0),
        ("\U0001f4b5", "دلار آمریکا", "price_dollar_rl", 0),
        ("\U0001f947", "طلای ۱۸ عیار (هر گرم)", "tgju_gold_irg18", 0),
        ("\U0001fa99", "سکه امامی", "sekee", 0),
    ]
    iran_lines = []
    for icon, label, key, dec in iran:
        val = tg_value(cur, key)
        if val is None:
            continue
        iran_lines.append(
            f"{RLM}{icon} {label}: <b>{fa_price(val, dec)} تومان</b>{fa_change(cur, key)}"
        )
    world = [
        ("\u20bf", "Bitcoin (BTC)", "crypto-bitcoin", 2),
        ("\u039e", "Ethereum (ETH)", "crypto-ethereum", 2),
        ("\U0001f947", "Gold (XAU)", "ons", 2),
        ("\U0001f6e2\ufe0f", "Brent Oil", "oil_brent", 2),
    ]
    world_lines = []
    for icon, label, key, dec in world:
        val = tg_value(cur, key)
        if val is None:
            continue
        world_lines.append(
            f"{icon} <b>{label}</b>: <b>${en_price(val, dec)}</b>{en_change(cur, key)}"
        )
    if not iran_lines and not world_lines:
        return ""

    divider = f"{RLM}━━━━━━━━━━━━━━━"
    parts = [f"{RLM}📊 <b>نبض بازار در یک نگاه</b>"]
    if iran_lines:
        parts.append(divider)
        parts.append(f"{RLM}🇮🇷 <b>بازار ایران</b>")
        parts.extend(iran_lines)
    if world_lines:
        parts.append(divider)
        parts.append(f"{RLM}🌍 <b>بازار جهانی</b>")
        parts.append(f"{RLM}<blockquote>" + "\n".join(world_lines) + "</blockquote>")
    parts.append(divider)
    parts.append(f'{RLM}📡 <a href="{CHANNEL_URL}">@{CHANNEL_HANDLE}</a>')
    return "\n".join(parts)[:TEXT_LIMIT]


def send_telegram(token: str, chat_id: str, text: str) -> None:
    _tg_call("sendMessage", token, {
        "chat_id": chat_id, "text": text,
        "parse_mode": "HTML", "disable_web_page_preview": "true",
    })


def send_telegram_photo(token: str, chat_id: str, photo: str, caption: str) -> None:
    _tg_call("sendPhoto", token, {
        "chat_id": chat_id, "photo": photo,
        "caption": caption, "parse_mode": "HTML",
    })


def item_image(el: ET.Element) -> str:
    enc = el.find("enclosure")
    if enc is not None:
        url = (enc.get("url") or "").strip()
        kind = (enc.get("type") or "").lower()
        if url and (kind.startswith("image") or url.split("?")[0].lower().endswith(
            (".jpg", ".jpeg", ".png", ".webp", ".gif")
        )):
            return url
    for tag in (MEDIA_NS + "content", MEDIA_NS + "thumbnail"):
        m = el.find(tag)
        if m is not None and (m.get("url") or "").strip():
            return m.get("url").strip()
    return ""


def fetch_items() -> list[dict]:
    items: list[dict] = []
    for source_name, url in SOURCES:
        try:
            root = ET.fromstring(http_get(url, timeout=25, retries=2))
        except Exception as e:
            log.warning("source %s failed: %s", source_name, e)
            continue
        for item in root.iter("item"):
            title = clean(item.findtext("title"))
            link = (item.findtext("link") or "").strip()
            desc = clean(item.findtext("description") or item.findtext(CONTENT_NS))
            desc = re.sub(r"\s*The post .*? appeared first on [^.]*\.", "", desc).strip()
            if link:
                items.append({
                    "title": title, "link": link, "desc": desc,
                    "source": source_name, "image": item_image(item),
                    "categories": [(c.text or "").strip() for c in item.findall("category")],
                })
    return items


def translate_pair(en_title: str, en_desc: str) -> tuple[str, str]:
    # 1) AI fluent translation if GEMINI_API_KEY is set
    ai = translate_with_gemini(en_title, en_desc)
    if ai:
        return ai
    # 2) Fallback: translate title & description separately for cleaner structure
    title_fa = translate(en_title)
    desc_fa = translate(en_desc[:500]) if en_desc else ""
    return title_fa, desc_fa


def build_message(item: dict, dry_run: bool = False) -> str:
    en_title = item["title"]
    en_desc = item["desc"]
    if dry_run:
        title_fa, desc_fa = en_title, en_desc
    else:
        title_fa, desc_fa = translate_pair(en_title, en_desc)

    esc = html.escape
    title_fa = fix_mixed_rtl(normalize_persian(fa_digits(title_fa)))
    desc_fa = fix_mixed_rtl(normalize_persian(fa_digits(desc_fa)))

    footer = (
        f'{RLM}━━━━━━━━━━━━━━━\n'
        f'{RLM}🔗 منبع: <a href="{esc(item["link"], quote=True)}">{esc(item["source"])}</a>\n'
        f'{RLM}📡 {LRI}<a href="{CHANNEL_URL}">@{CHANNEL_HANDLE}</a>{PDI}'
    )
    limit = PHOTO_CAPTION_LIMIT if item.get("image") else TEXT_LIMIT
    head_fa = f"{RLM}⚡ <b>{esc(title_fa)}</b>"
    head_en = f"<blockquote>🇬🇧 <b>Original</b>"
    fixed = len(head_fa) + len(head_en) + len(footer) + 40
    room = max(0, limit - fixed)
    fa_room = int(room * 0.55)
    en_room = max(0, room - fa_room)

    while True:
        dfa = trim_text(desc_fa, fa_room)
        den = trim_text(en_desc, en_room)
        body = head_fa
        if dfa:
            body += "\n\n" + esc(dfa)
        en_block = f"<blockquote>🇬🇧 <b>Original</b>\n\n<b>{esc(en_title)}</b>"
        if den:
            en_block += "\n\n" + esc(den)
        en_block += "</blockquote>"
        body += "\n\n" + RLM + en_block
        body += "\n\n" + footer
        if len(body) <= limit or (fa_room == 0 and en_room == 0):
            break
        fa_room = int(fa_room * 0.85) if fa_room >= 40 else 0
        en_room = int(en_room * 0.85) if en_room >= 40 else 0
    item["_title_fa"] = title_fa
    return body


def send_digest(token: str | None, chat_id: str | None,
                dry_run: bool = False, force: bool = False) -> int:
    daily = load_daily()
    if daily.get("date") != today_str():
        return 0
    if not force and daily.get("digest_sent") == today_str():
        return 0
    items = daily.get("items", [])[-5:]
    if not items:
        return 0
    esc = html.escape
    divider = f"{RLM}━━━━━━━━━━━━━━━"
    lines = [
        f"{RLM}🗞 <b>خلاصه خبرهای مهم امروز</b>",
        f"{RLM}📅 <i>{fa_digits(today_str())}</i>",
        divider,
    ]
    for i, x in enumerate(items, start=1):
        raw_title = (x.get("title") or "").replace(RLM, "")
        title = fix_mixed_rtl(normalize_persian(trim_text(raw_title, 70)))
        lines.append(
            f'{RLM}🔹 {fa_digits(str(i))}. '
            f'<b><a href="{esc(x["link"], quote=True)}">{esc(title)}</a></b>'
        )
    lines.append(divider)
    lines.append(f'{RLM}📡 <a href="{CHANNEL_URL}">@{CHANNEL_HANDLE}</a>')
    body = "\n\n".join(lines)[:TEXT_LIMIT]
    if dry_run:
        print("=" * 40)
        print(body)
    else:
        send_telegram(token, chat_id, body)  # type: ignore[arg-type]
    daily["digest_sent"] = today_str()
    save_daily(daily)
    log.info("digest sent (%d items)", len(items))
    return 1


def send_prices(token: str | None, chat_id: str | None, dry_run: bool = False) -> int:
    body = build_prices_message()
    if not body:
        log.info("prices: nothing")
        return 0
    if dry_run:
        print("=" * 40)
        print(body)
    else:
        send_telegram(token, chat_id, body)  # type: ignore[arg-type]
    log.info("prices sent")
    return 1


def run_once(token: str | None, chat_id: str | None,
             dry_run: bool = False, limit: int | None = None,
             newest: bool = True) -> int:
    seen = load_seen()
    items = fetch_items()
    if not newest:
        items.reverse()
    fresh = [it for it in items if it["link"] not in seen]
    now = time.time()
    new: list[dict] = []
    for it in fresh:
        if importance(it) < 3:
            seen[it["link"]] = now
            continue
        new.append(it)

    cap = limit if limit is not None else MAX_PER_RUN
    to_post = new[:cap]
    for it in new[cap:]:
        seen[it["link"]] = now

    if fresh:
        save_seen(seen)

    if not to_post:
        return 0

    titles = load_titles()
    daily = load_daily()
    if daily.get("date") != today_str():
        daily = {"date": today_str(), "digest_sent": "", "items": []}

    posted = 0
    for it in to_post:
        if len(daily.get("items", [])) >= DAILY_MAX:
            seen[it["link"]] = time.time()
            save_seen(seen)
            log.info("daily cap reached, skip: %s", it["title"][:60])
            continue
        tokens = title_tokens(it["title"])
        if is_duplicate(tokens, titles):
            seen[it["link"]] = time.time()
            save_seen(seen)
            log.info("skip duplicate: %s", it["title"][:70])
            continue
        try:
            msg = build_message(it, dry_run=dry_run)
        except Exception as e:
            log.error("build failed for %s: %s", it["title"][:60], e)
            continue
        if dry_run:
            print("=" * 40)
            print(msg)
        else:
            try:
                if it.get("image"):
                    try:
                        send_telegram_photo(token, chat_id, it["image"], msg)
                    except Exception as e:
                        log.warning("photo failed (%s); falling back to text", e)
                        send_telegram(token, chat_id, msg)
                else:
                    send_telegram(token, chat_id, msg)
            except Exception as e:
                log.error("send failed for %s: %s", it["title"][:60], e)
                continue
        seen[it["link"]] = time.time()
        save_seen(seen)
        titles.append(" ".join(sorted(tokens)))
        save_titles(titles)
        daily.setdefault("items", []).append({
            "title": it.get("_title_fa", it["title"]),
            "link": it["link"],
        })
        daily["items"] = daily["items"][-30:]
        save_daily(daily)
        posted += 1
        if not dry_run and posted < len(to_post):
            time.sleep(POST_DELAY)
    if posted:
        log.info("posted %d item(s)", posted)
    return posted


def check_sources() -> int:
    total = 0
    for name, url in SOURCES:
        try:
            root = ET.fromstring(http_get(url, timeout=25, retries=2))
            n = sum(1 for _ in root.iter("item"))
            print(f"OK   {name:20s} {n:3d} items")
            total += n
        except Exception as e:
            print(f"FAIL {name:20s} {e}")
    return 0 if total else 1


_STOP = False


def _install_signals() -> None:
    def _handler(signum, _frame):
        global _STOP
        log.info("signal %s; shutting down", signum)
        _STOP = True
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _handler)
        except (ValueError, OSError):
            pass


def _setup_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--loop", action="store_true")
    ap.add_argument("--interval", type=int, default=10)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--newest-first", action="store_true")
    ap.add_argument("--digest", action="store_true")
    ap.add_argument("--prices", action="store_true")
    ap.add_argument("--check-sources", action="store_true")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args(argv)
    _setup_logging(args.verbose)
    if args.check_sources:
        return check_sources()
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHANNEL_ID", "").strip()
    if not args.dry_run and (not token or not chat_id):
        log.error("set TELEGRAM_BOT_TOKEN and TELEGRAM_CHANNEL_ID first")
        return 1
    if args.prices:
        send_prices(token, chat_id, args.dry_run)
        return 0
    if args.digest:
        send_digest(token, chat_id, args.dry_run, force=True)
        return 0
    newest = True
    if args.loop and not args.once:
        _install_signals()
        while not _STOP:
            try:
                run_once(token, chat_id, args.dry_run, args.limit, newest)
            except Exception as e:
                log.exception("run_once failed: %s", e)
            try:
                if digest_due():
                    send_digest(token, chat_id, args.dry_run)
            except Exception as e:
                log.exception("digest failed: %s", e)
            if _STOP:
                break
            for _ in range(args.interval * 60):
                if _STOP:
                    break
                time.sleep(1)
    else:
        run_once(token, chat_id, args.dry_run, args.limit, newest)
        try:
            if digest_due():
                send_digest(token, chat_id, args.dry_run)
        except Exception as e:
            log.exception("digest failed: %s", e)
    return 0


if __name__ == "__main__":
    sys.exit(main())
