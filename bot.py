#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
CryptoGraph - Bilingual Crypto News Telegram Bot
Python 3.10+ | Standard library only

Translation: Gemini first (high quality) → Google Translate fallback (reliability)
"""

from __future__ import annotations

import argparse
import html
import io
import uuid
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
from email.utils import parsedate_to_datetime

from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any

try:
    from PIL import Image
except ImportError:
    Image = None  # type: ignore[assignment,misc]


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
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip().strip('"').strip("'")

SOURCES = [
    ("Cointelegraph", "https://cointelegraph.com/rss"),
    ("Decrypt", "https://decrypt.co/feed"),
    ("BeInCrypto", "https://beincrypto.com/feed/"),
    ("The Block", "https://www.theblock.co/rss.xml"),
]

BASE_DIR = Path(__file__).resolve().parent
LOGO_PATH = Path(os.environ.get("CRYPTOGRAPH_LOGO_PATH", str(BASE_DIR / "cryptograph_watermark.png")))

SEEN_FILE = BASE_DIR / "seen.json"
TITLES_FILE = BASE_DIR / "seen_titles.json"
DAILY_FILE = BASE_DIR / "daily.json"
PRICES_STATE_FILE = BASE_DIR / "prices_state.json"

DIGEST_HOUR = int(os.environ.get("DIGEST_HOUR", "21"))
DAILY_MAX = int(os.environ.get("DAILY_MAX", "15"))
IMPORTANT_MIN_SCORE = int(os.environ.get("IMPORTANT_MIN_SCORE", "0"))
MAX_PER_RUN = int(os.environ.get("MAX_PER_RUN", "1"))
POST_DELAY = int(os.environ.get("POST_DELAY", "60"))

# خبرهایی که از انتشارشان بیشتر از این تعداد دقیقه گذشته باشد، کلاً کنار گذاشته می‌شوند.
# 0 = بدون محدودیت
MAX_AGE_MINUTES = int(os.environ.get("MAX_AGE_MINUTES", "180"))

# هر چند ساعت یک بار پیام قیمت‌ها به‌طور خودکار ارسال شود.
# 0 = غیرفعال
PRICE_INTERVAL_HOURS = int(os.environ.get("PRICE_INTERVAL_HOURS", "6"))

# حداقل فاصله بین تلاش‌های ناموفق قیمت‌ها (ثانیه)
PRICE_RETRY_MIN_SECONDS = int(os.environ.get("PRICE_RETRY_MIN_SECONDS", "1800"))

# محدودیت‌های تلگرام بر حسب UTF-16 code units (نه code points!)
# تلگرام caption عکس را ۱۰۲۴ و متن را ۴۰۹۶ واحد حساب می‌کند.
PHOTO_CAPTION_LIMIT = 950
TEXT_LIMIT = 3900

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 Chrome/120 Safari/537.36"
)

FA_DIGITS_TABLE = str.maketrans(
    "0123456789",
    "۰۱۲۳۴۵۶۷۸۹"
)

RLM = "\u200f"
LRI = "\u2066"
PDI = "\u2069"

BIDI_RE = re.compile(r"[\u200e\u200f\u202a-\u202e\u2066-\u2069]")
PERSIAN_RE = re.compile(r"[\u0600-\u06FF]")

# کدهای لاتین مثل P-521، P-256، BTC-USD، ETH/USDT نباید به رقم فارسی تبدیل شوند.
LATIN_CODE_RE = re.compile(r"[A-Za-z]+(?:[-_/]?\d+[A-Za-z0-9]*)+")


# ============================================================
# TIME AND FILES
# ============================================================

def now_tehran() -> datetime:
    return datetime.now(tz=TEHRAN_TZ)


def today_str() -> str:
    return now_tehran().strftime("%Y-%m-%d")


def digest_due() -> bool:
    return now_tehran().hour >= DIGEST_HOUR


def tg_len(text: str) -> int:
    """طول پیام بر حسب UTF-16 code units (معیار واقعی تلگرام)."""
    return len(text.encode("utf-16-le")) // 2


def atomic_write_json(path: Path, data: Any) -> None:
    tmp = path.with_name(path.name + ".tmp")

    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())

    os.replace(tmp, path)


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
        seen = dict(sorted(seen.items(), key=lambda x: x[1])[-3000:])
    atomic_write_json(SEEN_FILE, seen)


def load_titles() -> list[str]:
    data = load_json(TITLES_FILE, [])
    return data if isinstance(data, list) else []


def save_titles(titles: list[str]) -> None:
    atomic_write_json(TITLES_FILE, titles[-300:])


def load_daily() -> dict:
    data = load_json(DAILY_FILE, {})
    return data if isinstance(data, dict) else {}


def save_daily(data: dict) -> None:
    atomic_write_json(DAILY_FILE, data)


def ensure_daily(daily: dict) -> dict:
    if not isinstance(daily.get("items"), list):
        daily["items"] = []
    if not isinstance(daily.get("date"), str):
        daily["date"] = today_str()
    if not isinstance(daily.get("digest_sent"), str):
        daily["digest_sent"] = ""
    return daily


def load_prices_state() -> dict:
    data = load_json(PRICES_STATE_FILE, {})
    return data if isinstance(data, dict) else {}


def save_prices_state(data: dict) -> None:
    atomic_write_json(PRICES_STATE_FILE, data)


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
) -> bytes:

    if params:
        separator = "&" if "?" in url else "?"
        url += separator + urllib.parse.urlencode(params)

    req = urllib.request.Request(url, headers={"User-Agent": UA})

    last_error: Exception | None = None

    for attempt in range(retries):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as response:
                return response.read()

        except urllib.error.HTTPError as e:
            if 400 <= e.code < 500 and e.code != 429:
                raise PermanentHTTPError(f"HTTP {e.code}: {url}") from e
            last_error = e

        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last_error = e

        if attempt + 1 < retries:
            time.sleep(backoff * (attempt + 1))

    raise RuntimeError(f"HTTP request failed: {last_error}")


def http_post_json(
    url: str,
    payload: dict,
    headers: dict | None = None,
    timeout: int = 30,
    retries: int = 2,
) -> dict:

    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")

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

    last_error: Exception | None = None

    for attempt in range(retries):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as response:
                return json.loads(response.read().decode("utf-8", "replace"))

        except urllib.error.HTTPError as e:
            error_body = e.read().decode("utf-8", "replace")
            message = f"HTTP {e.code}: {_short_api_error(error_body)}"
            # خطاهای 4xx (به‌جز 429) دائمی هستند
            if 400 <= e.code < 500 and e.code != 429:
                raise RuntimeError(message) from e
            last_error = RuntimeError(message)

        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last_error = e

        if attempt + 1 < retries:
            time.sleep(2 * (attempt + 1))

    raise RuntimeError(f"HTTP request failed: {last_error}")


def _short_api_error(error_body: str) -> str:
    """پیام خطای کوتاه: message، status و reasonهای خطا."""
    try:
        err = json.loads(error_body).get("error") or {}
    except Exception:
        return error_body[:400]

    message = (err.get("message") or "").strip()
    status = (err.get("status") or "").strip()

    reasons = []
    for item in err.get("details") or []:
        reason = item.get("reason")
        if reason and reason not in reasons:
            reasons.append(reason)

    parts = [p for p in [status, message, ",".join(reasons)] if p]
    return " | ".join(parts) or error_body[:400]


# ============================================================
# TELEGRAM
# ============================================================

def _tg_call(
    method: str,
    token: str,
    payload: dict,
    timeout: int = 25,
    retries: int = 4,
) -> dict:

    url = f"https://api.telegram.org/bot{token}/{method}"
    body = urllib.parse.urlencode(payload).encode()

    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "User-Agent": UA,
            "Content-Type": "application/x-www-form-urlencoded",
        },
    )

    last_error: Exception | None = None

    for attempt in range(retries):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as response:
                raw = response.read().decode("utf-8", "replace")

            data = json.loads(raw)

            if data.get("ok"):
                return data

            if data.get("error_code") == 429:
                wait = int(data.get("parameters", {}).get("retry_after", 5)) + 1
                log.warning("Telegram rate limit. Waiting %s seconds.", wait)
                last_error = RuntimeError(f"Telegram rate limit (retry_after={wait})")
                if attempt + 1 < retries:
                    time.sleep(wait)
                    continue
                break

            raise RuntimeError(
                f"Telegram error: {data.get('description', raw[:200])}"
            )

        except urllib.error.HTTPError as e:
            error_body = e.read().decode("utf-8", "replace")

            if e.code == 429:
                wait = 5
                try:
                    data = json.loads(error_body)
                    wait = int(data.get("parameters", {}).get("retry_after", 5)) + 1
                except Exception:
                    pass

                log.warning("Telegram rate limit. Waiting %s seconds.", wait)
                last_error = e

                if attempt + 1 < retries:
                    time.sleep(wait)
                    continue
                break

            if 400 <= e.code < 500 and e.code != 429:
                raise PermanentHTTPError(
                    f"Telegram HTTP {e.code}: {error_body[:200]}"
                ) from e

            last_error = e

        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last_error = e

        if attempt + 1 < retries:
            time.sleep(2 * (attempt + 1))

    raise RuntimeError(f"Telegram request failed: {last_error}")


def send_telegram(token: str, chat_id: str, message: str) -> None:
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


def send_telegram_photo(token: str, chat_id: str, photo: str, caption: str) -> None:
    """Send a news image with the CryptoGraph watermark at the top-left."""
    if Image is not None and LOGO_PATH.is_file():
        try:
            req = urllib.request.Request(photo, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=25) as response:
                raw_image = response.read()

            base = Image.open(io.BytesIO(raw_image)).convert("RGBA")
            mark = Image.open(LOGO_PATH).convert("RGBA")
            mark_size = max(56, int(min(base.size) * 0.15))
            mark.thumbnail((mark_size, mark_size), Image.Resampling.LANCZOS)
            alpha = mark.getchannel("A").point(lambda value: int(value * 0.82))
            mark.putalpha(alpha)
            margin = max(12, int(min(base.size) * 0.025))
            base.alpha_composite(mark, (margin, margin))

            output = io.BytesIO()
            base.convert("RGB").save(output, format="JPEG", quality=92, optimize=True)
            image_bytes = output.getvalue()
            boundary = "----CryptoGraph" + uuid.uuid4().hex
            fields = {"chat_id": chat_id, "caption": caption, "parse_mode": "HTML"}
            chunks = []
            for key, value in fields.items():
                chunks.extend([
                    f"--{boundary}\r\n".encode(),
                    f'Content-Disposition: form-data; name="{key}"\r\n\r\n'.encode(),
                    str(value).encode("utf-8"), b"\r\n",
                ])
            chunks.extend([
                f"--{boundary}\r\n".encode(),
                b'Content-Disposition: form-data; name="photo"; filename="cryptograph-news.jpg"\r\n',
                b"Content-Type: image/jpeg\r\n\r\n", image_bytes, b"\r\n",
                f"--{boundary}--\r\n".encode(),
            ])
            body = b"".join(chunks)
            url = f"https://api.telegram.org/bot{token}/sendPhoto"
            request = urllib.request.Request(
                url, data=body, method="POST",
                headers={"User-Agent": UA, "Content-Type": f"multipart/form-data; boundary={boundary}"},
            )
            with urllib.request.urlopen(request, timeout=40) as response:
                result = json.loads(response.read().decode("utf-8", "replace"))
            if not result.get("ok"):
                raise RuntimeError(result.get("description", "Telegram sendPhoto failed"))
            return
        except Exception as exc:
            log.warning("CryptoGraph watermark failed; sending original image instead: %s", exc)

    # Fallback: keep the original photo flow if Pillow/logo/download is unavailable.
    _tg_call(
        "sendPhoto", token,
        {"chat_id": chat_id, "photo": photo, "caption": caption, "parse_mode": "HTML"},
    )


# ============================================================
# TEXT CLEANING AND PERSIAN
# ============================================================

def clean(text: str | None) -> str:
    text = text or ""
    text = re.sub(r"(?is)<(script|style).*?>.*?</\1>", " ", text)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text)
    return " ".join(text.split())


def fa_digits(text: str) -> str:
    """ارقام فارسی، ولی کدهای لاتین مثل P-521 سالم می‌مانند."""
    text = text or ""
    protected: list[str] = []

    def protect(match: re.Match) -> str:
        protected.append(match.group(0))
        return f"\x00T{len(protected) - 1}\x00"

    text = LATIN_CODE_RE.sub(protect, text)
    text = text.translate(FA_DIGITS_TABLE)

    for index, token in enumerate(protected):
        text = text.replace(f"\x00T{index}\x00", token)

    return text


def has_persian(text: str | None) -> bool:
    return bool(PERSIAN_RE.search(text or ""))


PERSIAN_RULES = [
    # ============================================
    # نام‌های خاص
    # ============================================
    (r"\bبیت\s*کوین\b", "بیت‌کوین"),
    (r"\bبیتکوین\b", "بیت‌کوین"),
    (r"\bلایت\s*کوین\b", "لایت‌کوین"),
    (r"\bبلک\s*راک\b", "بلک‌راک"),
    (r"\bوال\s*استریت\b", "وال‌استریت"),
    (r"\bکوین\s*بیس\b", "کوین‌بیس"),

    # ============================================
    # واژگان تخصصی
    # ============================================
    (r"\bاستیبل\s*کوین\b", "استیبل‌کوین"),
    (r"\bآلت\s*کوین\b", "آلت‌کوین"),
    (r"\bمیم\s*کوین\b", "میم‌کوین"),
    (r"\bدی\s*فای\b", "دیفای"),
    (r"\bان\s*چین\b", "آن‌چین"),
    (r"\bآف\s*چین\b", "آف‌چین"),
    (r"اسپات\s*ETF", "صندوق قابل معاملهٔ اسپات"),
    (r"ETF\s+اسپات", "صندوق قابل معاملهٔ اسپات"),

    # ============================================
    # نیم‌فاصله و املای فارسی
    # ============================================
    (r"سرمایه\s+گذار(ی|ان|ین|انه)?", r"سرمایه‌گذار\1"),
    (r"رمز\s+نگاری", "رمزنگاری"),
    (r"رمز\s+ارز(ها|یی|ی)?", r"رمزارز\1"),
    (r"راه\s+اندازی", "راه‌اندازی"),
    (r"ماینینگ", "استخراج"),
    (r"نرخ\s+بهره\s+بهره", "نرخ بهره"),
    (r"\bرالی\b", "روند صعودی"),
    (r"به\s+عنوان", "به‌عنوان"),
    (r"به\s+طور", "به‌طور"),
    (r"به\s+صورت", "به‌صورت"),
    (r"به\s+نقل\s+از", "به‌نقل از"),
    (r"به\s+دلیل", "به‌دلیل"),
    (r"به\s+خاطر", "به‌خاطر"),
    (r"به\s+سبب", "به‌سبب"),

    # ============================================
    # اصلاح همزه (رایج در Google Translate)
    # ============================================
    (r"تایید", "تأیید"),
    (r"تاثیر", "تأثیر"),
    (r"موسسه", "مؤسسه"),

    # ============================================
    # ترجمه‌زدگی‌زدایی: افعال و عبارات اداری
    # ============================================
    (r"(?<![\u0600-\u06FF])نمی[\s\u200c]*باشد\b", "نیست"),
    (r"(?<![\u0600-\u06FF])نمی[\s\u200c]*باشند\b", "نیستند"),
    (r"(?<![\u0600-\u06FF])می[\s\u200c]*باشد\b", "است"),
    (r"(?<![\u0600-\u06FF])می[\s\u200c]*باشند\b", "هستند"),
    (r"در\s+حال\s+حاضر", "اکنون"),
    (r"در\s+رابطه\s+با", "دربارهٔ"),
    (r"در\s+ارتباط\s+با", "دربارهٔ"),
    (r"در\s+خصوص", "دربارهٔ"),
    (r"به\s+منظور\s+این\s+که", "تا"),
    (r"به\s+منظور\s+این‌که", "تا"),
    (r"به\s+منظور\s+آن\s+که", "تا"),
    (r"به\s+منظور\s+آن‌که", "تا"),
    (r"به\s+منظور", "برای"),
    (r"با\s+توجه\s+به\s+این\s+که", "چون"),
    (r"با\s+توجه\s+به\s+این‌که", "چون"),
    (r"در\s+صورتی\s+که", "اگر"),
    (r"در\s+صورت\s+این\s+که", "اگر"),
    (r"از\s+این\s+رو", "پس"),
    (r"لازم\s+به\s+ذکر\s+است\s+که\s*", ""),
    (r"لازم\s+به\s+ذکر\s+است\s*", ""),
    (r"شایان\s+ذکر\s+است\s+که\s*", ""),
    (r"شایان\s+ذکر\s+است\s*", ""),
    (r"قابل\s+ذکر\s+است\s+که\s*", ""),
    (r"قابل\s+ذکر\s+است\s*", ""),
    (r"باید\s+گفت\s+که\s*", ""),
    (r"می\s+توان\s+گفت\s+که\s*", ""),

    # ============================================
    # حذف کلیشه‌های اداری
    # ============================================
    (r"گفتنی\s+است\s+که\s*", ""),
    (r"گفتنی\s+است\s*", ""),
    (r"همچنین\s+لازم\s+به\s+ذکر\s+است\s+که\s*", ""),

    # ============================================
    # حذف «که» اضافی
    # ============================================
    (r"قرار\s+است\s+که", "قرار است"),
    (r"گفته\s+می[\s\u200c]*شود\s+که", "گفته می‌شود"),

    # ============================================
    # بهبود افعال گزارش‌دهی (تأکید قبل از تاکید!)
    # ============================================
    (r"تاکید\s+داشت\s+که", "تأکید کرد که"),
    (r"تاکید\s+داشت", "تأکید کرد"),
    (r"تاکید", "تأکید"),
    (r"بیان\s+داشت\s+که", "گفت"),
    (r"بیان\s+داشت", "گفت"),
    (r"اشاره\s+داشت\s+که", "اشاره کرد که"),
    (r"اشاره\s+داشت", "اشاره کرد"),
    (r"تصریح\s+داشت\s+که", "تصریح کرد که"),
    (r"تصریح\s+داشت", "تصریح کرد"),
    (r"اظهار\s+کرد\s+که", "گفت"),
    (r"بیان\s+کرد\s+که", "گفت"),

    # ============================================
    # جایگزینی «گردد» با «شود» (بسیار رایج در Google)
    # ============================================
    (r"(?<![\u0600-\u06FF])می[\s\u200c]*گردد\b", "می‌شود"),
    (r"(?<![\u0600-\u06FF])می[\s\u200c]*گردند\b", "می‌شوند"),
    (r"خواهد\s+گردید\b", "خواهد شد"),
    (r"(?<![\u0600-\u06FF])گردید\b", "شد"),

    # ============================================
    # ساده‌سازی ساخت‌های مجهول
    # ============================================
    (r"مورد\s+استفاده\s+قرار\s+می[\s\u200c]*گیرد", "استفاده می‌شود"),
    (r"مورد\s+استفاده\s+قرار\s+گرفت", "استفاده شد"),
    (r"مورد\s+بررسی\s+قرار\s+می[\s\u200c]*گیرد", "بررسی می‌شود"),
    (r"مورد\s+بررسی\s+قرار\s+گرفت", "بررسی شد"),
    (r"مورد\s+توجه\s+قرار\s+گرفت", "توجه را جلب کرد"),

    # ============================================
    # افعال روان‌تر
    # ============================================
    (r"افزایش\s+پیدا\s+کرد", "بالا رفت"),
    (r"افزایش\s+یافت", "بالا رفت"),
    (r"کاهش\s+پیدا\s+کرد", "پایین آمد"),
    (r"کاهش\s+یافت", "پایین آمد"),
    (r"منجر\s+به\s+(.+?)\s+شد", r"به \1 انجامید"),
    (r"باعث\s+افزایش\s+(.+?)\s+شد", r"\1 را بالا برد"),
    (r"باعث\s+کاهش\s+(.+?)\s+شد", r"\1 را پایین آورد"),

    # ============================================
    # اصلاحات عمومی
    # ============================================
    (r"به\s+کمک\s+هوش\s+مصنوعی", "مبتنی بر هوش مصنوعی"),
    (r"منحنی\s+بیضی\b", "منحنی بیضوی"),
    (r"جزئیات\s+را\s+پنهان\s+می‌کند", "از افشای جزئیات خودداری می‌کند"),
    (r"در\s+حال\s+توسعه", "در دست توسعه"),
    (r"دقایق\s+فدرال\s+رزرو", "صورت‌جلسهٔ فدرال رزرو"),
    (r"دقایق\s+کمیتهٔ\s+بازار", "صورت‌جلسهٔ کمیتهٔ بازار"),
    (r"جایگاه\s+خود\s+را\s+به\s+دست\s+آورد", "رشد کرد"),
    (
        r"حمله\s+استاندارد\s+به\s+دو\s+منحنی\s+بیضوی\s+را\s+شکست\s+می‌دهد",
        "در حمله به دو منحنی بیضوی از روش استاندارد بهتر عمل می‌کند",
    ),
]


def normalize_persian(text: str | None) -> str:
    text = (text or "").replace("ي", "ی").replace("ك", "ک")

    # ۱) قواعد واژگانی
    for pattern, replacement in PERSIAN_RULES:
        text = re.sub(pattern, replacement, text)

    # ۲) نیم‌فاصلهٔ «می» + فعل
    text = re.sub(
        r"(?<![\u0600-\u06FF])(ن?می)\s+([\u0600-\u06FF])",
        r"\1‌\2",
        text
    )

    # ۳) نیم‌فاصلهٔ «ها»، «های»، «هایی»، «تر»، «ترین»
    text = re.sub(
        r"([\u0600-\u06FF])\s+(هایی|های|ها|تر|ترین)(?![\u0600-\u06FF])",
        r"\1‌\2",
        text
    )

    # ۴) سه‌نقطه
    text = text.replace("...", "…")

    # ۵) درصد انگلیسی → فارسی
    text = text.replace("%", "٪")

    # ۶) جداکنندهٔ هزارگان (فقط بین ارقام) → ٬
    text = re.sub(r"(?<=\d),(?=\d{3}(?!\d))", "٬", text)

    # ۷) ممیز اعشار (فقط بین ارقام) → ٫
    text = re.sub(r"(?<=\d)\.(?=\d)", "٫", text)

    # ۸) یکدست‌سازی علائم نگارشی در متن فارسی
    # نشانه‌های ریاضی/فنی مانند + - = * / و تیکرهای لاتین دست‌نخورده می‌مانند.
    text = text.replace(",", "،").replace(";", "؛").replace("?", "؟")

    # ۹) حذف فاصلهٔ نامناسب پیش از علائم نگارشی فارسی
    text = re.sub(r"[ \t]+([،؛؟!…])", r"\1", text)
    text = re.sub(r"[ \t]+(:)", r"\1", text)

    # ۱۰) افزودن فاصله پس از علائم، فقط وقتی بلافاصله متن فارسی آمده باشد
    text = re.sub(
        r"([،؛؟!…:])([\u0600-\u06FF])",
        r"\1 \2",
        text
    )

    # ۱۱) تبدیل کوتیشن انگلیسی به گیومهٔ فارسی، فقط پیرامون عبارت فارسی
    text = re.sub(r'"([\u0600-\u06FF][^"\n]*[\u0600-\u06FF])"', r"«\1»", text)

    # ۱۲) فاصله‌های اضافه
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
# TRANSLATION — Gemini first, Google fallback
# ============================================================

TRANSLATION_INSTRUCTIONS = """تو یک مترجم خبری حرفه‌ای و سردبیر باسابقهٔ فارسی‌زبان هستی که سال‌ها برای خبرگزاری‌های اقتصادی ایران (مثل دنیای اقتصاد، اکوایران) قلم زده‌ای.
وظیفه: ترجمهٔ یک خبر انگلیسی به فارسی «طبیعی و روان» — به‌گونه‌ای که خواننده حس کند از اول به فارسی نوشته شده، نه ترجمه.

## اصول روانی (مهم‌ترین بخش)
۱. ترجمه‌زدگی ممنوع. اگر جمله‌ای در فارسی «بوی ترجمه» می‌دهد، بازنویسی‌اش کن.
۲. ترتیب واژه‌ها فارسی باشد: فاعل + مفعول + فعل. «را» سر جای طبیعی خودش بیاید.
۳. جملات بلند انگلیسی را به ۲ تا ۳ جملهٔ کوتاه‌تر بشکن.
۴. مجهول انگلیسی را در فارسی تا حد امکان به معلوم تبدیل کن یا با ساخت طبیعی بی‌فاعل بازگو کن.
۵. کلمات اداری و کلیشه‌ای را حذف کن:
   - «می‌باشد» → «است»
   - «می‌باشند» → «هستند»
   - «در حال حاضر» → «اکنون»
   - «در رابطه با» → «دربارهٔ»
   - «به منظور» → «برای»
   - «با توجه به این‌که» → «چون»
   - «از این رو» → «پس»
   - «لازم به ذکر است» → حذف کامل
   - «شایان ذکر است» → حذف کامل
   - «در صورت» → «اگر»
۶. «که» را بی‌جا تکرار نکن.
۷. افعال را دقیق و طبیعی انتخاب کن:
   - به‌جای «انجام شد» → «رونمایی شد / اجرا شد / راه‌اندازی شد / کلید خورد»
   - به‌جای «افزایش پیدا کرد» → «بالا رفت / رشد کرد»
   - به‌جای «منجر به ... شد» → «به ... انجامید»
۸. لحن خبری، بی‌طرف، محکم — مثل خبرگزاری رسمی.

## قواعد سخت
۱. هیچ کلمهٔ انگلیسی در خروجی نباشد؛ نام‌ها و تیکرها را به فارسی برگردان.
۲. عنوان حداکثر ۱۰ کلمه، خبری، جذاب، بدون کلیک‌بیت.
۳. خلاصه ۲ تا ۳ جملهٔ فارسی روان با لحن رسمی.
۴. اعداد، ارقام و درصدها را دقیقاً حفظ کن (با ارقام فارسی).
۵. نیم‌فاصله درست: می‌شود، بیت‌کوین، سرمایه‌گذاری، رمزارزها، به‌عنوان، به‌طور.
۶. نشانه‌گذاری کامل و طبیعی باشد؛ از علائم لازم مانند «، . ؛ : ؟ ! …» و در موارد مناسب از پرانتز، کروشه و گیومهٔ فارسی «» استفاده کن.
۷. نشانه‌های فنی و ریاضی مانند «- = + _ * & ^ % $ # @ ! × / \\ | { } [ ]» را فقط در جای درست و مطابق متن منبع حفظ کن؛ آن‌ها را بی‌دلیل حذف یا به متن اضافه نکن.
۸. فاصله‌گذاری درست باشد: قبل از علائم نگارشی فاصله نگذار و پس از آن‌ها در صورت نیاز یک فاصله بیاور؛ نمونه: «سلام، دنیا.»
۹. اعداد بزرگ با جداکنندهٔ فارسی (٬): ۱۰٬۰۰۰ دلار.

## نمونه‌های بازنویسی
❌ «قیمت بیت‌کوین افزایش یافت در حالی که سرمایه‌گذاران منتظر تصمیم فدرال رزرو هستند.»
✅ «بیت‌کوین در حالی بالا رفت که سرمایه‌گذاران منتظر تصمیم فدرال رزرو هستند.»

❌ «این شرکت اعلام کرد که قصد دارد که یک صرافی جدید را راه‌اندازی کند.»
✅ «این شرکت از راه‌اندازی یک صرافی تازه خبر داد.»

❌ «تحلیلگران معتقد هستند که بازار در حال حاضر در وضعیت خوبی می‌باشد.»
✅ «به باور تحلیلگران، بازار اکنون وضعیت خوبی دارد.»

❌ «این اقدام به منظور افزایش امنیت پلتفرم انجام شده است.»
✅ «این اقدام برای بالا بردن امنیت پلتفرم انجام شد.»

❌ «با توجه به این که قیمت نفت افزایش یافته است، تورم نیز بالا رفته است.»
✅ «قیمت نفت که بالا رفته، تورم را هم با خود برده است.»

❌ «این ابزار مورد استفاده قرار می‌گیرد.»
✅ «این ابزار استفاده می‌شود.»

❌ «این طرح مورد توجه قرار گرفت.»
✅ «این طرح توجه را جلب کرد.»

❌ «قیمت بیت‌کوین افزایش یافت و به ۱۰۰٬۰۰۰ دلار رسید.»
✅ «بیت‌کوین بالا رفت و به ۱۰۰٬۰۰۰ دلار رسید.»

## نام افراد (به فارسی، نه لاتین)
Michael Saylor → مایکل سیلر
Elon Musk → ایلان ماسک
Jerome Powell → جروم پاول
Donald Trump → دونالد ترامپ
Goldman Sachs → گلدمن ساکس
JPMorgan → جی‌پی‌مورگان

## واژه‌نامهٔ اجباری
Bitcoin → بیت‌کوین، BTC → بیت‌کوین
Ethereum → اتریوم، ETH → اتریوم
Solana → سولانا، SOL → سولانا
XRP → ریپل، Ripple → ریپل
Binance → بایننس، Coinbase → کوین‌بیس
BlackRock → بلک‌راک، Tether → تتر
ETF → صندوق قابل معامله، Spot ETF → صندوق قابل معاملهٔ اسپات
SEC → کمیسیون بورس و اوراق بهادار آمریکا
CFTC → کمیسیون معاملات آتی کالای آمریکا
Fed → فدرال رزرو، FOMC → کمیتهٔ بازار آزاد فدرال
Fed minutes → صورت‌جلسهٔ فدرال رزرو
FOMC minutes → صورت‌جلسهٔ کمیتهٔ بازار آزاد فدرال
stablecoin → استیبل‌کوین، whale → نهنگ، airdrop → ایردراپ
bullish → صعودی، bearish → نزولی
rally → رالی صعودی، surge → جهش، crash → سقوط
plunge → ریزش شدید، collapse → فروپاشی
halving → هاوینگ، mining → استخراج
DeFi → امور مالی غیرمتمرکز، NFT → توکن غیرمثلی
hack → هک، exploit → بهره‌کشی امنیتی، breach → نشت داده
lawsuit → شکایت قضایی، settlement → توافق
liquidation → تسویهٔ اجباری (لیکوییدیشن)
regulation → مقررات، regulator → نهاد نظارتی
institutional → نهادی، retail → خرد
adoption → پذیرش، partnership → همکاری
upgrade → ارتقا، launch → رونمایی
record high → رکورد جدید، all-time high → سقف تاریخی
inflows → ورود سرمایه، outflows → خروج سرمایه
bankruptcy → ورشکستگی، insolvency → ناتوانی در پرداخت
treasury → خزانه، reserves → ذخایر
gained ground → رشد کرد، brace for → خود را آماده می‌کنند
tests $X → سطح X دلار را محک می‌زند
monetary tightening → انقباض پولی

## واژگان فنی پرکاربرد
spot → اسپات
futures → فیوچرز
options → اختیار معامله
market cap → ارزش بازار
volume → حجم معاملات
hashrate → نرخ هش
validator → اعتبارسنج
staking → استیکینگ
yield → بازده
protocol → پروتکل
bridge → پل (کراس‌چین)
token → توکن
coin → کوین
wallet → کیف پول
exchange → صرافی
listing → لیست شدن
delisting → حذف از صرافی
funding → تأمین مالی
raise → جذب سرمایه
seed round → دور بذری
valuation → ارزش‌گذاری
IPO → عرضهٔ عمومی اولیه
short squeeze → اسکوییز شورت
long → لانگ (خرید)
short → شورت (فروش)
leverage → اهرم
margin → مارجین
resistance → مقاومت
support → حمایت
breakout → شکست مقاومت
pullback → اصلاح
correction → اصلاح قیمت
bear market → بازار نزولی
bull market → بازار صعودی
altcoin → آلت‌کوین
memecoin → میم‌کوین
Layer 2 → لایه ۲
smart contract → قرارداد هوشمند
blockchain → بلاکچین
on-chain → آن‌چین
off-chain → آف‌چین
gas fee → کارمزد شبکه
transaction → تراکنش
block → بلوک
node → نود
fork → فورک (انشعاب)
hard fork → هارد فورک
soft fork → سوفت فورک
mainnet → مین‌نت
testnet → تست‌نت
whitepaper → وایت‌پیپر
roadmap → نقشهٔ راه

خروجی: فقط و فقط یک JSON با کلیدهای "title" و "summary". هیچ متن اضافی، هیچ backtick، هیچ توضیح."""


# مدل‌های قدیمی (1.5 و 2.0) بازنشسته شده‌اند؛ اول مدل‌های فعال امتحان می‌شوند.
GEMINI_MODELS = [
    "gemini-2.5-flash",
    "gemini-2.5-flash-lite",
    "gemini-flash-latest",
    "gemini-2.0-flash",
]


def _gemini_request(
    url: str,
    payload: dict,
    key: str,
) -> dict:
    """ارسال کلید در هدر x-goog-api-key؛ اگر 401 شد، تلاش با Bearer."""
    try:
        return http_post_json(
            url,
            payload,
            headers={"x-goog-api-key": key},
            timeout=30,
        )
    except Exception as e:
        if "HTTP 401" not in str(e):
            raise

        log.warning("Gemini x-goog-api-key failed: %s; retrying with Bearer", e)

        return http_post_json(
            url,
            payload,
            headers={"Authorization": f"Bearer {key}"},
            timeout=30,
        )


def _gemini_text(data: dict) -> str:
    """جمع‌کردن متن پاسخ و نادیده‌گرفتن بخش‌های فکری (thought) مدل."""
    for candidate in data.get("candidates") or []:
        parts = (candidate.get("content") or {}).get("parts") or []
        texts = []

        for part in parts:
            if part.get("thought"):
                continue

            text = (part.get("text") or "").strip()
            if text:
                texts.append(text)

        if texts:
            return "\n".join(texts).strip()

    return ""


def translate_with_gemini(
    en_title: str,
    en_desc: str,
) -> tuple[str, str] | None:

    if not GEMINI_API_KEY:
        return None

    prompt = (
        f"{TRANSLATION_INSTRUCTIONS}\n\n"
        f"English title: {en_title}\n\n"
        f"English summary: {en_desc[:800]}"
    )

    for model in GEMINI_MODELS:
        url = (
            "https://generativelanguage.googleapis.com/v1beta/"
            f"models/{model}:generateContent"
        )

        base_config: dict = {
            "responseMimeType": "application/json",
            "temperature": 0.25,
            "maxOutputTokens": 4096,
        }

        payloads = []

        if "2.5" in model:
            payloads.append({
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {
                    **base_config,
                    "thinkingConfig": {"thinkingBudget": 0},
                },
            })

        payloads.append({
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": base_config,
        })

        data = None
        last_error: Exception | None = None

        for index, payload in enumerate(payloads):
            try:
                data = _gemini_request(url, payload, GEMINI_API_KEY)
                break
            except Exception as e:
                last_error = e
                data = None

                # اگر payload اول (با thinkingConfig) شکست خورد، payload دوم را امتحان کن
                if index == 0 and len(payloads) > 1:
                    continue

                break

        if data is None:
            log.warning("Gemini %s failed: %s", model, last_error)
            continue

        try:
            candidates = data.get("candidates") or []
            if not candidates:
                log.warning("Gemini %s returned no candidates", model)
                continue

            raw = _gemini_text(data)
            if not raw:
                log.warning("Gemini %s returned empty text", model)
                continue

            raw = re.sub(r"^```(?:json)?\s*", "", raw)
            raw = re.sub(r"\s*```$", "", raw)

            result = json.loads(raw)

            title = (result.get("title") or "").strip()
            summary = (result.get("summary") or "").strip()

            if not title:
                log.warning("Gemini %s returned no title", model)
                continue

            title = normalize_persian(fa_digits(title))
            summary = normalize_persian(fa_digits(summary))

            if not has_persian(title):
                log.warning(
                    "Gemini %s title not in Persian: %s",
                    model,
                    title[:80],
                )
                continue

            log.info("Gemini %s: translation OK", model)
            return title, summary

        except Exception as e:
            log.warning("Gemini %s parse failed: %s", model, e)

    return None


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

    if not isinstance(data, list) or not data:
        return ""

    first = data[0]
    if not isinstance(first, list):
        return ""

    return "".join(
        part[0]
        for part in first
        if isinstance(part, list) and part and part[0]
    ).strip()


def _google_dict_chrome(text: str, target: str = "fa") -> str:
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

    if isinstance(data, list) and data and isinstance(data[0], str):
        return data[0].strip()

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

            translated = (
                data.get("responseData", {}).get("translatedText") or ""
            )

            parts.append(html.unescape(translated).strip())

            if line:
                time.sleep(1)

        output.append(" ".join(parts))

    return "\n".join(output).strip()


def translate(text: str, target: str = "fa") -> str:
    text = (text or "").strip()

    if not text:
        return ""

    translators = [
        ("Google GTX", _google_gtx),
        ("Google Dictionary", _google_dict_chrome),
        ("MyMemory", _mymemory),
    ]

    for name, function in translators:
        try:
            result = function(text, target)

            if not result:
                log.warning("%s returned empty output", name)
                continue

            if target == "fa" and not has_persian(result):
                log.warning(
                    "%s returned non-Persian output: %s",
                    name,
                    result[:80],
                )
                continue

            return normalize_persian(fa_digits(result))

        except Exception as e:
            log.warning("%s translation failed: %s", name, e)

    raise RuntimeError("All translation services failed")


def translate_pair(
    en_title: str,
    en_desc: str,
) -> tuple[str, str]:

    ai_result = translate_with_gemini(en_title, en_desc)

    if ai_result:
        title_ai, desc_ai = ai_result

        if (not desc_ai or not has_persian(desc_ai)) and en_desc:
            try:
                desc_ai = translate(en_desc[:600])
            except Exception as e:
                log.warning(
                    "Summary fallback failed (using Gemini output): %s",
                    e
                )

        return title_ai, desc_ai

    if GEMINI_API_KEY:
        log.info("Gemini unavailable, falling back to Google Translate")
    else:
        log.info("GEMINI_API_KEY not set; using Google Translate")

    try:
        title_fa = translate(en_title)
    except Exception as e:
        log.error(
            "Title translation completely failed; publishing English fallback: %s",
            e,
        )
        title_fa = en_title

    desc_fa = ""

    if en_desc:
        try:
            desc_fa = translate(en_desc[:600])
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
    "outage", "delisting", "delist", "rejected",
    "cftc", "treasury", "acquisition", "merger", "ipo",
    "insolvency", "contagion", "reserves", "depeg", "depegged",
    "attack", "vulnerability", "critical", "record-high",
}

MID_WORDS = {
    "bitcoin", "ethereum", "solana", "xrp", "rally",
    "surge", "million", "whale", "whales", "stablecoin",
    "stablecoins", "institutional", "partnership",
    "launch", "airdrop", "upgrade",
    "inflows", "outflows", "mining", "price",
}


def importance(item: dict) -> int:
    title = (item.get("title") or "").lower()
    words = set(re.findall(r"[a-z0-9-]+", title))

    score = 3 * len(words & HIGH_WORDS) + len(words & MID_WORDS)

    categories = " ".join(item.get("categories") or []).lower()

    if any(word in categories for word in ("breaking", "editor", "featured")):
        score += 3

    return score


def importance_label(item: dict) -> tuple[str, str]:
    score = importance(item)

    if score >= 6:
        return (
            "🚨 خبر داغ",
            "🚨 BREAKING NEWS",
        )

    if score >= 3:
        return (
            "⭐ خبر ویژه",
            "⭐ IMPORTANT NEWS",
        )

    return (
        "📰 تازه‌ترین خبر",
        "📰 NEWS",
    )


def sort_by_priority(items: list[dict], newest: bool) -> list[dict]:
    def key(item: dict) -> tuple[int, int, float]:
        score = importance(item)
        ts = item.get("published_ts", 0) or 0
        if ts > 0:
            return (score, 1, ts if newest else -ts)
        return (score, 0, 0)

    return sorted(items, key=key, reverse=True)


# ============================================================
# DUPLICATE DETECTION
# ============================================================

def title_tokens(title: str) -> set[str]:
    words = re.findall(r"[a-z0-9]+", (title or "").lower())

    return {
        word
        for word in words
        if word not in STOPWORDS and len(word) > 2
    }


def is_duplicate(tokens: set[str], seen_titles: list[str]) -> bool:
    """تشخیص تکراری با Jaccard؛ از رد شدن اخبار متفاوت جلوگیری می‌کند."""
    if not tokens:
        return False

    for old_raw in seen_titles:
        old = set(old_raw.split())
        if not old:
            continue

        smaller = min(len(tokens), len(old))
        if smaller < 3:
            continue

        union = len(tokens | old)
        if union == 0:
            continue

        similarity = len(tokens & old) / union

        if similarity >= 0.6:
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
    """تصویر خبر با اولویت‌بندی درست:
    1) enclosure با نوع image
    2) media:content با پسوند تصویر
    3) هر media:content (fallback)
    4) media:thumbnail
    """
    def good(url: str) -> bool:
        return url.startswith(("https://", "http://"))

    def is_image_ext(url: str) -> bool:
        return bool(
            re.search(r"\.(jpg|jpeg|png|webp|gif)(?:\?|$)", url, re.I)
        )

    # Priority 1: enclosure (معمولاً تصویر اصلی خبر)
    for child in element:
        if local_name(child.tag) == "enclosure":
            url = (child.get("url") or "").strip()
            kind = (child.get("type") or "").lower()
            if not good(url):
                continue
            if kind.startswith("image") or is_image_ext(url) or not kind:
                return url

    # Priority 2: media:content با پسوند تصویر
    for child in element.iter():
        if local_name(child.tag) == "content":
            url = (child.get("url") or "").strip()
            if good(url) and is_image_ext(url):
                return url

    # Priority 3: هر media:content (fallback)
    for child in element.iter():
        if local_name(child.tag) == "content":
            url = (child.get("url") or "").strip()
            kind = (child.get("type") or "").lower()
            medium = (child.get("medium") or "").lower()
            if not good(url):
                continue
            if kind.startswith(("video", "audio")) or medium in ("video", "audio"):
                continue
            return url

    # Priority 4: media:thumbnail
    for child in element.iter():
        if local_name(child.tag) == "thumbnail":
            url = (child.get("url") or "").strip()
            if good(url):
                return url

    return ""


def parse_published(value: str | None) -> float:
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


def parse_feed(root: ET.Element, source_name: str) -> list[dict]:
    result = []

    for element in root.iter():
        tag = local_name(element.tag)

        if tag not in ("item", "entry"):
            continue

        title = child_text(element, ("title",))

        # انتخاب درست <link>: در Atom، rel="alternate" یا بدون rel ارجح است
        link = ""
        fallback_link = ""
        for child in element:
            if local_name(child.tag) == "link":
                rel = (child.get("rel") or "alternate").lower()
                href = (child.get("href") or "").strip()
                text = (child.text or "").strip()
                url = href or text

                if not url:
                    continue

                if rel in ("alternate", ""):
                    link = url
                    break

                if not fallback_link and rel != "self":
                    fallback_link = url

        if not link:
            link = fallback_link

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
                value = (child.get("term") or child.text or "").strip()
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
            raw = http_get(url, timeout=25, retries=2)
            root = ET.fromstring(raw)
            source_items = parse_feed(root, source_name)

            log.info(
                "%s: received %d items",
                source_name,
                len(source_items),
            )

            items.extend(source_items)

        except Exception as e:
            log.warning("Source %s failed: %s", source_name, e)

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

def build_message(item: dict, dry_run: bool = False) -> str:
    # پاکسازی bidi از عنوان/خلاصه انگلیسی هم
    en_title = BIDI_RE.sub("", clean(item.get("title")))
    en_desc = BIDI_RE.sub("", clean(item.get("desc")))

    if dry_run:
        title_fa = en_title
        desc_fa = en_desc
    else:
        title_fa, desc_fa = translate_pair(en_title, en_desc)

    # translate_pair خروجی را نرمال‌سازی می‌کند؛ اما در مسیر dry_run و fallback
    # انگلیسی، نیاز به نرمال‌سازی مجدد است. اینجا فقط یک بار اعمال می‌شود.
    if not dry_run:
        title_fa = fix_mixed_rtl(normalize_persian(fa_digits(title_fa)))
        desc_fa = fix_mixed_rtl(normalize_persian(fa_digits(desc_fa)))
    else:
        title_fa = fix_mixed_rtl(title_fa)
        desc_fa = fix_mixed_rtl(desc_fa)

    if not dry_run and not has_persian(title_fa):
        title_fa = "عنوان فارسی خبر در دسترس نیست"

    esc = html.escape
    fa_label, en_label = importance_label(item)

    score = importance(item)
    link = esc(item["link"], quote=True)
    source = esc(item.get("source", "CryptoGraph"))

    footer = (
        f"{RLM}🔗 <b>منبع خبر:</b> <a href=\"{link}\">{source}</a>\n"
        f"{RLM}📡 <a href=\"{CHANNEL_URL}\">@{CHANNEL_HANDLE}</a>"
    )

    limit = PHOTO_CAPTION_LIMIT if item.get("image") else TEXT_LIMIT

    fa_title = esc(title_fa)
    en_title_html = esc(en_title)

    fa_room = 500
    en_room = 500

    if limit <= PHOTO_CAPTION_LIMIT:
        fa_room = 240
        en_room = 240

    message = ""

    while True:
        fa_description = esc(trim_text(desc_fa, fa_room))
        en_description = esc(trim_text(en_desc, en_room))

        parts = [
            f"{RLM}<b>{esc(fa_label)}</b>",
            "",
            f"{RLM}<b>{fa_title}</b>",
        ]

        if fa_description:
            parts.extend(["", f"{RLM}💬 {fa_description}"])

        parts.extend([
            "",
            f"<blockquote>🇬🇧 <b>{esc(en_label)}</b>\n\n<b>{en_title_html}</b>",
        ])

        if en_description:
            parts.extend(["", en_description])

        parts.append("</blockquote>")
        parts.append("")
        parts.append(footer)

        message = "\n".join(parts)

        if tg_len(message) <= limit:
            break

        if fa_room == 0 and en_room == 0:
            # fallback فشرده
            short_fa_title = esc(trim_text(title_fa, 160))
            short_en_title = esc(trim_text(en_title, 160))

            message = (
                f"{RLM}<b>{esc(fa_label)}</b>\n\n"
                f"{RLM}<b>{short_fa_title}</b>\n\n"
                f"<blockquote>🇬🇧 <b>{esc(en_label)}</b>\n\n"
                f"<b>{short_en_title}</b></blockquote>\n\n"
                f"{footer}"
            )
            break

        fa_room = max(0, int(fa_room * 0.75))
        en_room = max(0, int(en_room * 0.75))

    item["_title_fa"] = title_fa
    return message


# ============================================================
# MARKET PRICES
# ============================================================

TGJU_URL = "https://call1.tgju.org/ajax.json"


def tgju_current() -> dict:
    data = json.loads(
        http_get(TGJU_URL, timeout=25, retries=2).decode("utf-8")
    )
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
        text = f"{float(value):,.{decimals}f}"
    except (TypeError, ValueError):
        return ""

    text = text.replace(",", "٬").replace(".", "٫")
    return fa_digits(text)


def fa_price(rial: float, decimals: int = 0) -> str:
    return fa_num(float(rial) / 10.0, decimals)


def en_price(value: float, decimals: int = 2) -> str:
    return f"{float(value):,.{decimals}f}"


def fa_change(current: dict, key: str) -> str:
    pct = tg_percent(current, key)

    if pct == 0:
        return ""

    if pct > 0:
        return f" 🟢 {LRI}▲ {fa_num(abs(pct), 1)}٪{PDI}"

    return f" 🔴 {LRI}▼ {fa_num(abs(pct), 1)}٪{PDI}"


def en_change(current: dict, key: str) -> str:
    pct = tg_percent(current, key)

    if pct == 0:
        return ""

    dot = "🟢" if pct > 0 else "🔴"
    sign = "+" if pct > 0 else ""

    return f" {dot} {LRI}<b>{sign}{pct:.2f}%</b>{PDI}"


def build_prices_message() -> str:
    try:
        current = tgju_current()
    except Exception as e:
        log.warning("TGJU request failed: %s", e)
        return ""

    iran_assets = [
        ("₿", "بیت‌کوین", "crypto-bitcoin-irr"),
        ("Ξ", "اتریوم", "crypto-ethereum-irr"),
        ("💵", "تتر", "crypto-tether-irr"),
        ("💲", "دلار آمریکا", "price_dollar_rl"),
        ("🥇", "طلای ۱۸ عیار", "tgju_gold_irg18"),
        ("🪙", "سکهٔ امامی", "sekee"),
    ]

    global_assets = [
        ("₿", "Bitcoin (BTC)", "crypto-bitcoin"),
        ("Ξ", "Ethereum (ETH)", "crypto-ethereum"),
        ("🥇", "Gold (XAU)", "ons"),
        ("🛢️", "Brent Oil", "oil_brent"),
    ]

    iran_lines = []
    for icon, label, key in iran_assets:
        value = tg_value(current, key)
        if value is None:
            continue
        iran_lines.append(
            f"{RLM}{icon} {label}: "
            f"<b>{fa_price(value)} تومان</b>"
            f"{fa_change(current, key)}"
        )

    global_lines = []
    for icon, label, key in global_assets:
        value = tg_value(current, key)
        if value is None:
            continue
        # ایزوله‌سازی RTL قیمت دلاری برای جلوگیری از به‌هم‌ریختگی bidi
        global_lines.append(
            f"{RLM}{icon} <b>{label}</b>: "
            f"<b>{LRI}${en_price(value)}{PDI}</b>"
            f"{en_change(current, key)}"
        )

    if not iran_lines and not global_lines:
        return ""

    sep = f"{RLM}▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬"
    now_hm = now_tehran().strftime("%H:%M")

    body_parts = [
        f"{RLM}📊 <b>گزارش لحظه‌ای بازار | MARKET WATCH</b>",
        f"{RLM}🕐 <i>زمان آخرین به‌روزرسانی: {fa_digits(now_hm)}</i>",
        sep,
    ]

    if iran_lines:
        body_parts.append(f"{RLM}🇮🇷 <b>بازار داخلی</b>")
        body_parts.extend(iran_lines)
        body_parts.append("")

    if global_lines:
        body_parts.append(f"{RLM}🌍 <b>GLOBAL MARKET</b>")
        body_parts.extend(global_lines)
        body_parts.append("")

    body = "\n".join(body_parts)

    footer_part = (
        f"{sep}\n"
        f"{RLM}📡 <a href=\"{CHANNEL_URL}\">@{CHANNEL_HANDLE}</a>"
    )

    # ابتدا بدنه را کوتاه کن تا جا برای فوتر بماند
    max_body = TEXT_LIMIT - tg_len(footer_part) - 2

    if tg_len(body) > max_body:
        lines = body.split("\n")
        while lines and tg_len("\n".join(lines)) > max_body:
            lines.pop()
        body = "\n".join(lines)

    message = f"{body}\n{footer_part}"

    return message


# ============================================================
# DAILY DIGEST
# ============================================================

def send_digest(
    token: str | None,
    chat_id: str | None,
    dry_run: bool = False,
    force: bool = False,
) -> int:

    daily = ensure_daily(load_daily())

    if daily.get("date") != today_str():
        return 0

    if not force and daily.get("digest_sent") == today_str():
        return 0

    items = daily["items"][-5:]
    if not items:
        return 0

    esc = html.escape

    lines = [
        f"{RLM}🗞 <b>مروری بر مهم‌ترین خبرهای امروز</b>",
        f"{RLM}🗞 <b>Today's Crypto News Digest</b>",
        f"{RLM}📅 <i>{fa_digits(today_str())}</i>",
        f"{RLM}▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬",
    ]

    for index, item in enumerate(items, start=1):
        title = normalize_persian(item.get("title") or "")
        title = trim_text(title, 100)

        lines.append(
            f'{RLM}🔹 {fa_digits(str(index))}. '
            f'<a href="{esc(item["link"], quote=True)}">'
            f'<b>{esc(title)}</b></a>'
        )

    lines.append(f"{RLM}▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬")
    lines.append(f'{RLM}📡 <a href="{CHANNEL_URL}">@{CHANNEL_HANDLE}</a>')

    body = "\n\n".join(lines)

    if dry_run:
        print("=" * 50)
        print(body)
    else:
        send_telegram(token, chat_id, body)  # type: ignore[arg-type]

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
        send_telegram(token, chat_id, message)  # type: ignore[arg-type]

    log.info("Market prices sent")
    return 1


def prices_due() -> bool:
    if PRICE_INTERVAL_HOURS <= 0:
        return False

    state = load_prices_state()
    now = time.time()

    last_attempt = state.get("last_attempt_ts") or 0
    last_sent = state.get("last_sent_ts") or 0

    # اگر اخیراً با موفقیت ارسال شده، صبر کن تا فاصلهٔ زمانی برسد
    if last_sent > 0 and (now - last_sent) < PRICE_INTERVAL_HOURS * 3600:
        return False

    # اگر اخیراً تلاش ناموفق بوده، حداقل PRICE_RETRY_MIN_SECONDS صبر کن
    if last_attempt > 0 and (now - last_attempt) < PRICE_RETRY_MIN_SECONDS:
        return False

    return True


def send_prices_if_due(
    token: str | None,
    chat_id: str | None,
    dry_run: bool = False,
) -> int:

    if not prices_due():
        return 0

    if not dry_run:
        state = load_prices_state()
        state["last_attempt_ts"] = time.time()
        save_prices_state(state)

    result = send_prices(token, chat_id, dry_run)

    if result and not dry_run:
        state = load_prices_state()
        state["last_sent_ts"] = time.time()
        save_prices_state(state)

    return result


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

    if not items:
        log.info("No news fetched")
        return 0

    # حذف خبرهای کهنه
    if MAX_AGE_MINUTES > 0:
        cutoff = time.time() - MAX_AGE_MINUTES * 60
        kept = []
        stale = 0

        for item in items:
            ts = item.get("published_ts", 0) or 0

            if ts and ts < cutoff:
                stale += 1
                seen[item["link"]] = time.time()
            else:
                kept.append(item)

        if stale:
            log.info(
                "Dropped %d stale item(s) older than %d minutes",
                stale,
                MAX_AGE_MINUTES,
            )
            if not dry_run:
                save_seen(seen)

        items = kept

    # اولویت: مهم‌ترها اول، سپس بر اساس تاریخ
    items = sort_by_priority(items, newest)

    fresh = [item for item in items if item["link"] not in seen]

    if not fresh:
        log.info("No new news")
        return 0

    if IMPORTANT_MIN_SCORE > 0:
        important = []
        filtered = 0

        for item in fresh:
            if importance(item) >= IMPORTANT_MIN_SCORE:
                important.append(item)
            else:
                filtered += 1
                seen[item["link"]] = time.time()

        if filtered:
            log.info("Filtered %d low-importance item(s)", filtered)
            if not dry_run:
                save_seen(seen)

        fresh = important

    if not fresh:
        log.info("No important news")
        return 0

    cap = limit if limit is not None else MAX_PER_RUN
    cap = max(1, cap)

    to_post = fresh[:cap]

    titles = load_titles()
    daily = ensure_daily(load_daily())

    if daily.get("date") != today_str():
        daily = {
            "date": today_str(),
            "digest_sent": "",
            "items": [],
        }

    posted = 0

    for item in to_post:
        if len(daily["items"]) >= DAILY_MAX:
            log.info("Daily post limit reached")
            break

        tokens = title_tokens(item["title"])

        if is_duplicate(tokens, titles):
            log.info("Duplicate skipped: %s", item["title"][:80])
            seen[item["link"]] = time.time()
            if not dry_run:
                save_seen(seen)
            continue

        try:
            message = build_message(item, dry_run=dry_run)
        except Exception as e:
            log.error(
                "Message build failed for %s: %s",
                item["title"][:70],
                e,
            )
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
                continue

        seen[item["link"]] = time.time()
        if not dry_run:
            save_seen(seen)

        if tokens:
            titles.append(" ".join(sorted(tokens)))
            if not dry_run:
                save_titles(titles)

        daily["items"].append({
            "title": item.get("_title_fa", item["title"]),
            "link": item["link"],
        })
        daily["items"] = daily["items"][-30:]

        if not dry_run:
            save_daily(daily)

        posted += 1

        log.info(
            "Published: %s | importance=%d",
            item["title"][:90],
            importance(item),
        )

        if not dry_run and posted < len(to_post):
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
            raw = http_get(url, timeout=25, retries=2)
            root = ET.fromstring(raw)
            items = parse_feed(root, name)

            print(f"OK   {name:20s} {len(items):4d} items")
            total += len(items)

        except Exception as e:
            failed += 1
            print(f"FAIL {name:20s} {e}")

    print("\n--------------------------------")
    print(f"Total news: {total}")
    print(f"Failed sources: {failed}")

    return 0 if total else 1


def check_gemini() -> int:
    print("\nGemini translation check\n")

    if not GEMINI_API_KEY:
        print("FAIL GEMINI_API_KEY is not set")
        return 1

    # فقط طول کلید چاپ می‌شود؛ نه prefix
    print(f"INFO key length={len(GEMINI_API_KEY)}")

    result = translate_with_gemini(
        "Bitcoin hits new record high as ETF inflows surge",
        "Bitcoin rose to a new all-time high on Monday as spot ETF inflows increased.",
    )

    if not result:
        print("FAIL Gemini translation failed (see warnings above)")
        return 1

    title, summary = result
    print(f"OK   title:   {title}")
    print(f"OK   summary: {summary}")
    return 0


# ============================================================
# SIGNALS AND LOGGING
# ============================================================

_STOP = False


def _install_signals() -> None:
    def handler(signum, _frame):
        global _STOP
        log.info("Received signal %s. Stopping...", signum)
        _STOP = True

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, handler)
        except (ValueError, OSError):
            pass


def _setup_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


# ============================================================
# COMMAND LINE
# ============================================================

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="CryptoGraph bilingual Telegram news bot"
    )

    run_mode = parser.add_mutually_exclusive_group()
    run_mode.add_argument("--once", action="store_true", help="Run once and exit")
    run_mode.add_argument("--loop", action="store_true", help="Run continuously")

    parser.add_argument("--interval", type=int, default=10, help="Minutes between checks")
    parser.add_argument("--dry-run", action="store_true", help="Test without sending or saving state")
    parser.add_argument("--limit", type=int, default=None, help="Maximum posts per run")

    sort_mode = parser.add_mutually_exclusive_group()
    sort_mode.add_argument("--oldest-first", action="store_true", help="Publish oldest news first")
    sort_mode.add_argument("--newest-first", action="store_true", help="Publish newest news first")

    parser.add_argument("--digest", action="store_true", help="Send daily digest now")
    parser.add_argument("--prices", action="store_true", help="Send market prices now")
    parser.add_argument("--check-sources", action="store_true", help="Check RSS and Atom feeds")
    parser.add_argument("--check-gemini", action="store_true", help="Check Gemini translation")
    parser.add_argument("-v", "--verbose", action="store_true")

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

    if args.check_gemini:
        return check_gemini()

    token = TELEGRAM_TOKEN
    chat_id = TELEGRAM_CHAT_ID

    if not args.dry_run and (not token or not chat_id):
        log.error("Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHANNEL_ID first")
        return 1

    if args.prices:
        try:
            send_prices(token, chat_id, args.dry_run)
            return 0
        except Exception:
            log.exception("Price publishing failed")
            return 1

    if args.digest:
        try:
            send_digest(token, chat_id, args.dry_run, force=True)
            return 0
        except Exception:
            log.exception("Digest publishing failed")
            return 1

    # اگر --oldest-first داده شده → قدیمی‌ها اول؛ در غیر این صورت جدیدها اول
    newest = not args.oldest_first

    if args.loop and not args.once:
        _install_signals()

        log.info("CryptoGraph bot started")
        log.info("Channel: @%s", CHANNEL_HANDLE)
        log.info("Sources: %d", len(SOURCES))
        log.info("Interval: %d minutes", args.interval)
        log.info("Maximum posts per run: %s", args.limit or MAX_PER_RUN)
        log.info("Max news age: %d minutes", MAX_AGE_MINUTES)
        log.info("Auto prices every: %d hours", PRICE_INTERVAL_HOURS)
        log.info("Price retry min: %d seconds", PRICE_RETRY_MIN_SECONDS)
        log.info("Daily digest hour: %d", DIGEST_HOUR)
        log.info(
            "Translation: %s",
            "Gemini → Google fallback"
            if GEMINI_API_KEY
            else "Google Translate only (GEMINI_API_KEY not set)",
        )

        while not _STOP:
            try:
                run_once(token, chat_id, args.dry_run, args.limit, newest)
            except Exception:
                log.exception("News processing failed")

            try:
                if digest_due():
                    send_digest(token, chat_id, args.dry_run)
            except Exception:
                log.exception("Daily digest failed")

            try:
                send_prices_if_due(token, chat_id, args.dry_run)
            except Exception:
                log.exception("Auto price publishing failed")

            if _STOP:
                break

            for _ in range(args.interval * 60):
                if _STOP:
                    break
                time.sleep(1)

        log.info("CryptoGraph stopped")

    else:
        try:
            run_once(token, chat_id, args.dry_run, args.limit, newest)

            if digest_due():
                send_digest(token, chat_id, args.dry_run)

            send_prices_if_due(token, chat_id, args.dry_run)

        except Exception:
            log.exception("Run failed")
            return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
