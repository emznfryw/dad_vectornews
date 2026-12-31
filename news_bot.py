from datetime import date, datetime, timedelta
import email.utils
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from zoneinfo import ZoneInfo

from ai_orchestrator import summarize_news, summarize_weekly_digest
from companies import COMPANIES
from earnings_calendar import (
    fetch_all_earnings,
    fetch_tradingview_market_caps,
    needs_earnings_refresh,
)
from official_sources import fetch_official_news

SEEN_FILE = "seen.json"
WEEKLY_ARCHIVE_FILE = "weekly_archive.json"
WEEKLY_ARCHIVE_DAYS = 14
MAX_WEEKLY_ARCHIVE = 250
WEBAPP_DATA_FILE = os.path.join("docs", "data.json")
DEFAULT_WEBAPP_URL = "https://emznfryw.github.io/dad_vectornews/"
MAX_SEEN_ITEMS = 1000
CANDIDATES_PER_COMPANY = 5  # Сколько свежих новостей даём ИИ на разбор по каждой компании
TIMEZONE = ZoneInfo("Europe/Stockholm")
QUIET_START_HOUR = 22  # С 22:00 по Стокгольму бот молчит
QUIET_END_HOUR = 8     # До 08:30 по Стокгольму бот молчит
QUIET_END_MINUTE = 30
# Целевые слоты расписания по времени Стокгольма (работает круглый год: CET зимой и CEST летом)
SCHEDULE_SLOTS_MINUTES = (
    9 * 60 + 30,   # 09:30
    12 * 60 + 0,   # 12:00
    15 * 60 + 0,   # 15:00
    20 * 60 + 30,  # 20:30
)
# Еженедельная воскресная сводка — воскресенье в 19:00 по Стокгольму (CET/CEST)
WEEKLY_SLOT_MINUTES = 19 * 60

# Убираем только совсем пустые каталожные страницы (не новости), а рыночный шум оставляем с пометкой (ШУМ)
SKIP_PHRASES = [
    "stock price and data",
    "stock price, news, quote",
    "market cap –",
    "stock price, guru trades",
    "stock quote",
]

TONE_ICONS = {
    "позитив": "🟢 Позитив",
    "нейтрально": "⚪ Нейтрально",
    "риск": "🔴 Риск",
}


TONE_DOTS = {
    "позитив": "🟢",
    "нейтрально": "⚪",
    "риск": "🔴",
}

GROUP_ICONS = {
    "Авиация и космос": "✈️",
    "Дроны, роботы и ИИ": "🤖",
    "Технологии и телеком": "💻",
    "Биотех (kr)": "🧬",
    "Аккумуляторы (€)": "🔋",
}

MONTHS_RU = {
    1: "января",
    2: "февраля",
    3: "марта",
    4: "апреля",
    5: "мая",
    6: "июня",
    7: "июля",
    8: "августа",
    9: "сентября",
    10: "октября",
    11: "ноября",
    12: "декабря",
}


MONTHS_SHORT_RU = {
    1: "янв",
    2: "фев",
    3: "мар",
    4: "апр",
    5: "мая",
    6: "июн",
    7: "июл",
    8: "авг",
    9: "сен",
    10: "окт",
    11: "ноя",
    12: "дек",
}


def get_tz_label(now=None):
    """Возвращает текущее обозначение часового пояса Стокгольма (CET зимой, CEST летом)."""
    current = now or datetime.now(TIMEZONE)
    return current.strftime("%Z") or "CET"


def is_scheduled_slot(now=None):
    """
    Проверяем, попал ли плановый запуск GitHub Actions в нужный слот Стокгольма
    (09:30, 12:00, 15:00, 20:30). Окно [-5, +50] мин учитывает возможную задержку
    cron на GitHub и надёжно отсекает «чужой» сезонный слот при переходе CET ↔ CEST.
    """
    current = now or datetime.now(TIMEZONE)
    now_min = current.hour * 60 + current.minute
    return any(-5 <= (now_min - slot) <= 50 for slot in SCHEDULE_SLOTS_MINUTES)


def is_weekly_scheduled_slot(now=None):
    """Воскресенье 19:00 по Стокгольму (окно [-5, +54] мин, работает и в CET, и в CEST)."""
    current = now or datetime.now(TIMEZONE)
    if current.weekday() != 6:
        return False
    now_min = current.hour * 60 + current.minute
    return -5 <= (now_min - WEEKLY_SLOT_MINUTES) <= 54


def get_edition_info():
    """Возвращает дату, время Стокгольма и название текущего выпуска."""
    now = datetime.now(TIMEZONE)
    date_str = f"{now.day} {MONTHS_RU[now.month]}"
    time_str = now.strftime("%H:%M")

    hour = now.hour
    if 6 <= hour < 11 or (hour == 11 and now.minute < 30):
        edition = "Утренний брифинг"
    elif hour < 14 or (hour == 14 and now.minute < 30):
        edition = "Дневной брифинг"
    elif hour < 18:
        edition = "Перед открытием США"
    elif hour < 23:
        edition = "Вечерний брифинг"
    else:
        edition = "Ночной брифинг"

    return date_str, time_str, edition


EXCHANGE_LABELS = {
    "NasdaqGS": "Nasdaq",
    "NasdaqGM": "Nasdaq",
    "NasdaqCM": "Nasdaq",
    "NMS": "Nasdaq",
    "NYSE": "NYSE",
    "NYQ": "NYSE",
    "ASE": "NYSE American",
    "NYSE American": "NYSE American",
    "Stockholm": "Nasdaq Stockholm",
    "STO": "Nasdaq Stockholm",
    "Frankfurt": "Frankfurt",
    "FRA": "Frankfurt",
}


def fetch_quote(company):
    """Забираем цену, дневной %, 3-месячную историю и 52-недельный диапазон через Yahoo Finance."""
    symbol = company.get("quote_symbol") or company["ticker"]
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(symbol)}?interval=1d&range=3mo"
    request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    try:
        raw_body = None
        for attempt in range(2):
            try:
                with urllib.request.urlopen(request, timeout=12) as response:
                    raw_body = response.read().decode("utf-8")
                break
            except Exception:
                if attempt == 0:
                    time.sleep(1.0)
                    continue
                raise
        data = json.loads(raw_body)
        result = data["chart"]["result"][0]
        meta = result["meta"]
        timestamps = result.get("timestamp") or []
        quote_block = result["indicators"]["quote"][0]
        raw_closes = quote_block.get("close") or []
        raw_vols = quote_block.get("volume") or []

        # Часовой пояс САМОЙ БИРЖИ (America/New_York / Europe/Stockholm / Europe/Berlin),
        # чтобы поздние сделки США после 23:00 UTC не создавали лишний календарный день в Стокгольме
        exch_tz_name = meta.get("exchangeTimezoneName")
        try:
            exch_tz = ZoneInfo(exch_tz_name) if exch_tz_name else TIMEZONE
        except Exception:
            exch_tz = TIMEZONE

        history = []
        vol_by_day = {}
        for idx, ts in enumerate(timestamps):
            close = raw_closes[idx] if idx < len(raw_closes) else None
            vol = raw_vols[idx] if idx < len(raw_vols) else None
            if close is not None:
                history.append([int(ts), round(float(close), 4)])
            if vol is not None and vol >= 0:
                d_key = datetime.fromtimestamp(int(ts), tz=exch_tz).date()
                vol_by_day[d_key] = max(int(vol), vol_by_day.get(d_key, 0))

        price = meta.get("regularMarketPrice")
        if price is None and history:
            price = history[-1][1]

        market_ts = int(meta.get("regularMarketTime") or (history[-1][0] if history else time.time()))
        market_day = datetime.fromtimestamp(market_ts, tz=exch_tz).date()

        if price is not None:
            rounded_price = round(float(price), 4)
            if history:
                last_day = datetime.fromtimestamp(history[-1][0], tz=exch_tz).date()
                if market_day <= last_day:
                    history[-1][1] = rounded_price
                else:
                    history.append([market_ts, rounded_price])
            else:
                history.append([market_ts, rounded_price])

        # Синхронизируем regularMarketVolume с хвостом объёмов (у Frankfurt Yahoo часто отдаёт 0 в баре)
        reg_vol = meta.get("regularMarketVolume")
        if isinstance(reg_vol, (int, float)) and reg_vol > 0:
            vol_by_day[market_day] = max(int(reg_vol), vol_by_day.get(market_day, 0))

        prev_close = history[-2][1] if len(history) >= 2 else meta.get("chartPreviousClose")
        change_pct = ((price - prev_close) / prev_close * 100.0) if (price and prev_close) else 0.0

        sparkline = [pt[1] for pt in history[-6:]]
        raw_exchange = meta.get("fullExchangeName") or meta.get("exchangeName") or ""
        exchange = EXCHANGE_LABELS.get(raw_exchange, raw_exchange)

        low_52w = meta.get("fiftyTwoWeekLow")
        high_52w = meta.get("fiftyTwoWeekHigh")
        regular_period = (meta.get("currentTradingPeriod") or {}).get("regular") or {}
        trading_start = int(regular_period["start"]) if regular_period.get("start") else None
        trading_end = int(regular_period["end"]) if regular_period.get("end") else None
        last_trade_ts = int(meta["regularMarketTime"]) if meta.get("regularMarketTime") else None

        # Считаем объём последней сессии относительно среднего за предыдущие 20 завершённых торговых дней
        ordered_vol_days = sorted(d for d, v in vol_by_day.items() if v > 0)
        latest_vol = vol_by_day[ordered_vol_days[-1]] if ordered_vol_days else None
        prior_vols = [vol_by_day[d] for d in ordered_vol_days[:-1]][-20:]
        avg_vol_20d = int(round(sum(prior_vols) / len(prior_vols))) if len(prior_vols) >= 5 else None
        now_live_ts = int(time.time())
        is_open_now = bool(trading_start and trading_end and trading_start <= now_live_ts <= trading_end)
        volume_partial = bool(is_open_now and avg_vol_20d and latest_vol and latest_vol < avg_vol_20d)
        volume_ratio = round(latest_vol / avg_vol_20d, 2) if (latest_vol and avg_vol_20d) else None
        turnover = round(latest_vol * float(price), 2) if (latest_vol and price) else None

        if volume_partial:
            volume_signal = "partial"
        elif volume_ratio is None:
            volume_signal = ""
        elif volume_ratio >= 2.5:
            volume_signal = "surge"
        elif volume_ratio >= 1.6:
            volume_signal = "high"
        elif volume_ratio <= 0.6:
            volume_signal = "low"
        else:
            volume_signal = "normal"

        return {
            "price": round(float(price), 4) if price is not None else None,
            "change_pct": round(float(change_pct), 2),
            "sparkline": sparkline,
            "history": history,
            "low_52w": round(float(low_52w), 4) if low_52w is not None else None,
            "high_52w": round(float(high_52w), 4) if high_52w is not None else None,
            "volume": latest_vol,
            "avg_volume_20d": avg_vol_20d,
            "volume_ratio": volume_ratio,
            "volume_partial": volume_partial,
            "volume_signal": volume_signal,
            "turnover": turnover,
            "exchange": exchange,
            "market_ts": last_trade_ts,
            "trading_start": trading_start,
            "trading_end": trading_end,
        }
    except Exception:
        return {
            "price": None,
            "change_pct": None,
            "sparkline": [],
            "history": [],
            "low_52w": None,
            "high_52w": None,
            "volume": None,
            "avg_volume_20d": None,
            "volume_ratio": None,
            "volume_partial": False,
            "volume_signal": "",
            "turnover": None,
            "exchange": "",
            "market_ts": None,
            "trading_start": None,
            "trading_end": None,
        }


MARKET_BENCHMARKS = [
    {"symbol": "^GSPC", "label": "S&P 500", "short": "S&P", "kind": "index"},
    {"symbol": "^IXIC", "label": "Nasdaq", "short": "Nasdaq", "kind": "index"},
    {"symbol": "^OMX", "label": "OMXS30", "short": "OMX", "kind": "index"},
    {"symbol": "SEK=X", "label": "USD/SEK", "short": "USD/SEK", "kind": "fx"},
    {"symbol": "EURSEK=X", "label": "EUR/SEK", "short": "EUR/SEK", "kind": "fx"},
]


def fetch_market_context(prev_context=None):
    """
    Забираем 5 рыночных ориентиров (индексы + курсы к шведской кроне) за 3 месяца (0% ИИ):
    - 1Д (%) — точное изменение к прошлой сессии;
    - 1Н (%) — точное изменение за 6 торговых точек (синхронно с графиком 1Н);
    - 1М (%) — точное изменение за 30 календарных дней (синхронно с графиком 1М);
    - 3М (%) — точное изменение за 3 месяца (синхронно с графиком 3М);
    - history (последние 12 торговых дней) — база для точного недельного расчёта в Воскресной сводке.
    """
    prev_by_sym = {item.get("symbol"): item for item in (prev_context or []) if isinstance(item, dict)}
    results = []
    for item in MARKET_BENCHMARKS:
        sym = item["symbol"]
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(sym)}?interval=1d&range=3mo"
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        entry = None
        try:
            raw_body = None
            for attempt in range(2):
                try:
                    with urllib.request.urlopen(req, timeout=10) as resp:
                        raw_body = resp.read().decode("utf-8")
                    break
                except Exception:
                    if attempt == 0:
                        time.sleep(1.0)
                        continue
                    raise
            data = json.loads(raw_body)
            res = data["chart"]["result"][0]
            meta = res["meta"]
            timestamps = res.get("timestamp") or []
            raw_closes = res["indicators"]["quote"][0].get("close") or []
            tz_name = meta.get("exchangeTimezoneName")
            try:
                ex_tz = ZoneInfo(tz_name) if tz_name else TIMEZONE
            except Exception:
                ex_tz = TIMEZONE

            by_day = {}
            for ts, close in zip(timestamps, raw_closes):
                if close is not None:
                    d_key = datetime.fromtimestamp(int(ts), tz=ex_tz).date()
                    by_day[d_key] = [int(ts), round(float(close), 4)]

            ordered_days = sorted(by_day.keys())
            hist = [by_day[d] for d in ordered_days]

            price = meta.get("regularMarketPrice")
            if price is None and hist:
                price = hist[-1][1]
            mts = int(meta.get("regularMarketTime") or (hist[-1][0] if hist else time.time()))
            market_day = datetime.fromtimestamp(mts, tz=ex_tz).date()
            if price is not None:
                rounded = round(float(price), 4)
                if ordered_days and market_day <= ordered_days[-1]:
                    by_day[ordered_days[-1]][1] = rounded
                else:
                    by_day[market_day] = [mts, rounded]
                ordered_days = sorted(by_day.keys())
                hist = [by_day[d] for d in ordered_days]

            prev_close = hist[-2][1] if len(hist) >= 2 else meta.get("chartPreviousClose")
            chg_1d = ((price - prev_close) / prev_close * 100.0) if (price and prev_close) else 0.0

            # Изменение за 1 неделю (6 торговых точек — синхронно с графиком 1Н)
            base_1w_price = hist[-6][1] if len(hist) >= 6 else (hist[0][1] if hist else None)
            chg_1w = (
                round((price - base_1w_price) / base_1w_price * 100.0, 2)
                if (price and base_1w_price)
                else None
            )

            # Изменение за 1 месяц (~30 календарных дней: берём последнюю точку <= market_day - 30d)
            target_1m_day = market_day - timedelta(days=30)
            base_1m_days = [d for d in ordered_days if d <= target_1m_day]
            if base_1m_days:
                base_1m_price = by_day[base_1m_days[-1]][1]
            elif len(hist) >= 22:
                base_1m_price = hist[-22][1]
            elif hist:
                base_1m_price = hist[0][1]
            else:
                base_1m_price = None
            chg_1m = (
                round((price - base_1m_price) / base_1m_price * 100.0, 2)
                if (price and base_1m_price)
                else None
            )

            # Изменение за 3 месяца (от старта 3-месячного окна — синхронно с графиком 3М)
            base_3m_price = hist[0][1] if len(hist) >= 25 else None
            chg_3m = (
                round((price - base_3m_price) / base_3m_price * 100.0, 2)
                if (price and base_3m_price)
                else None
            )

            if price is not None:
                entry = {
                    "symbol": sym,
                    "label": item["label"],
                    "short": item["short"],
                    "kind": item["kind"],
                    "price": round(float(price), 4),
                    "change_pct": round(float(chg_1d), 2),
                    "change_1w_pct": chg_1w,
                    "change_1m_pct": chg_1m,
                    "change_3m_pct": chg_3m,
                    "market_ts": mts,
                    "history": hist[-12:],
                }
        except Exception:
            entry = prev_by_sym.get(sym)

        if entry:
            results.append(entry)
        time.sleep(0.1)
    return results


def compute_weekly_benchmarks(market_context, week_monday, week_end):
    """Точный недельный % close-to-close для 5 рыночных ориентиров за ту же неделю, что и портфель."""
    weekly_list = []
    for item in market_context or []:
        hist = item.get("history") or []
        by_day = {}
        for pt in hist:
            if not isinstance(pt, (list, tuple)) or len(pt) < 2 or pt[1] is None:
                continue
            ts, val = int(pt[0]), float(pt[1])
            d = datetime.fromtimestamp(ts, tz=TIMEZONE).date()
            if d not in by_day or ts >= by_day[d][0]:
                by_day[d] = (ts, val)

        ordered = sorted(by_day.keys())
        base_days = [d for d in ordered if d < week_monday]
        week_days = [d for d in ordered if week_monday <= d <= week_end]
        if not base_days or not week_days:
            continue
        base_p = by_day[base_days[-1]][1]
        end_p = by_day[week_days[-1]][1]
        if base_p <= 0:
            continue
        weekly_list.append(
            {
                "symbol": item.get("symbol", ""),
                "label": item.get("label", ""),
                "short": item.get("short") or item.get("label", ""),
                "kind": item.get("kind", "index"),
                "price": round(end_p, 4),
                "week_pct": round((end_p - base_p) / base_p * 100.0, 2),
            }
        )
    return weekly_list


def format_market_line_telegram(items, pct_key="change_pct", prefix="Рынок"):
    """Компактная 1-строчная рыночная сводка (индексы + USD/SEK) для Telegram."""
    if not items:
        return ""
    parts = []
    for item in items:
        pct = item.get(pct_key)
        if pct is None:
            continue
        short = item.get("short") or item.get("label", "")
        if item.get("kind") == "fx":
            if short == "EUR/SEK":
                continue  # В компактной строке Telegram держим USD/SEK, а EUR/SEK виден в Mini App
            parts.append(f"{short} {float(item['price']):.2f} ({pct:+.1f}%)")
        else:
            parts.append(f"{short} {pct:+.1f}%")
    if not parts:
        return ""
    return f"{prefix}: " + " · ".join(parts)


MIN_LIQUID_TURNOVER = {
    "$": 250_000,
    "€": 230_000,
    "kr": 2_500_000,
}


def is_liquid_turnover(currency, turnover):
    """Отсекаем тонкий стакан (например, Франкфурт C7A0.F на €67K или шведский микрокап) от ложных всплесков объёма."""
    if turnover is None:
        return False
    try:
        val = float(turnover)
    except (TypeError, ValueError):
        return False
    min_req = MIN_LIQUID_TURNOVER.get(currency, 250_000)
    return val >= min_req


def format_volume_surge_line_telegram(quotes):
    """Если по ликвидной бумаге закрылся аномальный объём >= 2.0× — добавляем 1 короткую строку-радар."""
    surges = []
    for comp in COMPANIES:
        t = comp["ticker"]
        cur = comp.get("currency", "$")
        q = (quotes or {}).get(t) or {}
        ratio = q.get("volume_ratio")
        turnover = q.get("turnover")
        if (
            not q.get("volume_partial")
            and ratio is not None
            and ratio >= 2.0
            and is_liquid_turnover(cur, turnover)
        ):
            surges.append((ratio, t, q.get("change_pct")))
    if not surges:
        return ""
    surges.sort(reverse=True)
    bits = []
    for ratio, t, chg in surges[:3]:
        chg_txt = f" ({chg:+.1f}%)" if chg is not None else ""
        bits.append(f"<code>{t}</code> <b>{ratio:.1f}×</b>{chg_txt}")
    return "⚡ Повышенный объём: " + " · ".join(bits)


def fetch_all_quotes():
    """Собираем котировки по всем 14 бумагам портфеля."""
    quotes = {}
    print("Обновляю котировки по 14 компаниям...")
    for company in COMPANIES:
        q = fetch_quote(company)
        quotes[company["ticker"]] = q
        if q["price"] is not None:
            print(f"  {company['ticker']:7}: {q['price']} {company['currency']} ({q['change_pct']:+.2f}%)")
        else:
            print(f"  {company['ticker']:7}: котировка временно недоступна")
        time.sleep(0.15)
    return quotes


RETAIL_BLOG_SOURCES = (
    "motley fool",
    "trefis",
    "kalkine",
    "simply wall st",
    "24/7 wall st",
    "stocktwits",
    "fourweekmba",
    "pluang",
    "zacks",
    "tipranks",
)

NOTABLE_BANKS_AND_BROKERS = (
    "morgan stanley",
    "goldman sachs",
    "jpmorgan",
    "jp morgan",
    "bank of america",
    "bofa",
    "citigroup",
    "citi ",
    "ubs",
    "barclays",
    "jefferies",
    "wedbush",
    "bernstein",
    "evercore",
    "oppenheimer",
    "stifel",
    "raymond james",
    "rbc capital",
    "wells fargo",
    "td cowen",
    "cowen",
    "cantor fitzgerald",
    "needham",
    "william blair",
    "piper sandler",
    "b. riley",
    "craig-hallum",
    "northland",
    "deutsche bank",
    "hsbc",
    "mizuho",
    "btig",
    "leerink",
    "truist",
    "keybanc",
    "macquarie",
    "hsbc",
    "bnp paribas",
    "jefferies",
    "seaport",
    "roth capital",
    "canaccord",
)

NOTABLE_SHORT_SELLERS = (
    "michael burry",
    "scion asset",
    "майкл бьюрри",
    "бьюрри",
    "hindenburg research",
    "hindenburg",
    "muddy waters",
    "citron research",
    "kerrisdale",
    "grizzly research",
    "culper research",
    "fuzzy panda",
    "spruce point",
    "short-seller report",
    "short seller report",
    "публичный шорт",
    "открыл шорт",
    "открыл короткую позицию",
)

RATING_ACTION_RE = re.compile(
    r"(downgrad|upgrad|cuts?\s+price\s+target|lowers?\s+price\s+target|"
    r"raises?\s+price\s+target|trims?\s+price\s+target|slashes?\s+price\s+target|"
    r"initiates?\s+coverage|price\s+target\s+(cut|lowered|raised|to\s+\$)|"
    r"понизил[а-я]*\s+рейтинг|повысил[а-я]*\s+рейтинг|пересмотрел[а-я]*\s+рейтинг|"
    r"снизил[а-я]*\s+целевую\s+цену|повысил[а-я]*\s+целевую\s+цену|целевую\s+цену\s+до)",
    re.IGNORECASE,
)

OFFICIAL_DENIAL_RE = re.compile(
    r"(denies\s+(talks|report|rumors|merger|deal|acquisition|negotiations)|"
    r"denied\s+(talks|report|rumors|merger|deal)|"
    r"refutes?\s+(report|rumors|claims)|"
    r"официально\s+опроверг|опроверг[а-я]*\s+(слухи|сообщения|переговоры|информацию|сделку)|"
    r"официальное\s+опровержение)",
    re.IGNORECASE,
)


def clean_source_name(source):
    """Убираем случайные разделители вроде '| Cord Cutters News'."""
    cleaned = (source or "").strip(" |-·•—–")
    return cleaned or "Источник"


def classify_market_cap(mcap_usd):
    """Общепринятая биржевая шкала масштаба компании (в USD)."""
    if not isinstance(mcap_usd, (int, float)) or mcap_usd <= 0:
        return ""
    if mcap_usd >= 10_000_000_000:
        return "large"
    if mcap_usd >= 2_000_000_000:
        return "mid"
    if mcap_usd >= 300_000_000:
        return "small"
    return "micro"


def classify_price_risk(currency, price):
    """Зона риска требований бирж США (NYSE/Nasdaq ≥ $1.00): below_1 (< $1) или near_1 ($1.00–$1.25)."""
    if currency != "$" or price is None:
        return ""
    try:
        val = float(price)
    except (TypeError, ValueError):
        return ""
    if val <= 0:
        return ""
    if val < 1.0:
        return "below_1"
    if val <= 1.25:
        return "near_1"
    return ""


def should_promote_to_important(
    title="",
    snippet="",
    short_line="",
    summary="",
    source="",
    link="",
    is_official=False,
):
    """
    Программная страховка от перекоса «Важное vs Фон»:
    официальные документы, опровержения переговоров/сделок, пересмотры рейтингов/целевых цен
    инвестбанками и публичные шорты известных фондов НИКОГДА не должны оставаться в «Фоне».
    Возвращает (promote: bool, suggested_tone: str | None).
    """
    if is_official:
        return True, None

    src_low = clean_source_name(source).lower()
    if is_low_signal_url(link) or any(blog in src_low for blog in RETAIL_BLOG_SOURCES):
        return False, None

    blob = " ".join(
        str(part or "") for part in (title, snippet, short_line, summary)
    ).lower()
    if not blob.strip():
        return False, None

    # 1) Публичный шорт / отчёт известного фонда или шорт-селлера
    if any(marker in blob for marker in NOTABLE_SHORT_SELLERS):
        return True, "Риск"

    # 2) Официальное опровержение переговоров / сделки / слухов
    if OFFICIAL_DENIAL_RE.search(blob):
        return True, None

    # 3) Пересмотр рейтинга или целевой цены инвестбанком / брокерским домом
    if RATING_ACTION_RE.search(blob):
        has_bank = any(bank in blob for bank in NOTABLE_BANKS_AND_BROKERS)
        has_rating_ctx = any(
            kw in blob
            for kw in (
                "price target",
                "rating",
                "downgrade",
                "upgrade",
                "целевую цену",
                "рейтинг",
                "рекомендацию",
                "securities",
                "capital markets",
            )
        )
        if has_bank or has_rating_ctx:
            is_negative = any(
                neg in blob
                for neg in (
                    "downgrad",
                    "cuts price target",
                    "cut price target",
                    "lowers price target",
                    "lowered price target",
                    "trims price target",
                    "slashes price target",
                    "понизил рейтинг",
                    "снизил целевую цену",
                    "снизила целевую цену",
                )
            )
            return True, ("Риск" if is_negative else None)

    return False, None


STORY_STOP_WORDS = {
    # English generic / filler
    "the", "and", "for", "with", "that", "this", "from", "over", "after", "into",
    "about", "under", "more", "than", "says", "said", "report", "reports", "reported",
    "stock", "stocks", "share", "shares", "company", "could", "would", "will", "amid",
    "near", "some", "have", "been", "were", "their", "they", "what", "when", "where",
    "which", "while", "just", "also", "back", "still", "days", "week", "year", "years",
    "month", "million", "billion", "state", "states", "news", "update", "market",
    "parts", "less", "away", "getting", "major", "certain", "multiple", "according",
    "deal", "agreement", "order", "orders", "plans", "says", "could", "slips",
    # Company names (ticker already scopes comparison!)
    "boeing", "oracle", "palantir", "archer", "aviation", "virgin", "galactic",
    "spacex", "unusual", "machines", "xtend", "robotics", "active", "biotech",
    "xbrane", "biopharma", "catl", "vertical", "aerospace", "mobility", "tesla", "at&t",
    # Russian generic / filler
    "для", "под", "при", "без", "над", "что", "как", "или", "его", "это", "уже", "все",
    "акци", "компан", "рынк", "котиров", "доллар", "млрд", "млн", "миллиа", "миллио",
    "фон", "фоне", "посл", "может", "через", "такж", "данн", "сша", "год", "года",
    "нов", "крупн", "новост", "сообщ", "заяв", "провед", "рассматр", "привле",
    "участ", "выпуск", "работ", "итог", "рамк", "ряде", "часть", "более", "менее",
    "размер", "закупк", "связи", "самоле", "контра", "объем", "затрат", "капита",
    "сделк", "рыноч", "информ", "текущ", "сторон", "основ", "различ", "против",
}

STORY_CONCEPT_ALIASES = {
    # Кросс-языковые и синонимичные якоря для склейки пересказов одного события
    "inspections": "inspect", "inspection": "inspect", "checks": "inspect", "провер": "inspect",
    "cracks": "crack", "crack": "crack", "трещин": "crack", "дефект": "crack",
    "wings": "wing", "wing": "wing", "крыл": "wing",
    "757s": "757", "757-200": "757",
    "broadcom": "broadcom", "openai": "openai", "jalapeno": "jalapeno", "jalapeño": "jalapeno",
    "chips": "chip", "chip": "chip", "чип": "chip",
    "loan": "debt", "borrow": "debt", "borrowing": "debt", "lend": "debt",
    "кредит": "debt", "заем": "debt", "заём": "debt", "долг": "debt",
    "copper": "copper", "медн": "copper",
    "landlines": "landline", "landline": "landline", "телефон": "landline",
    "settlement": "settle", "урегулир": "settle",
    "attorneys": "ag_law", "attorney": "ag_law", "ag": "ag_law", "прокурор": "ag_law", "генпрокурор": "ag_law",
    "breach": "breach", "breaches": "breach",
    "anthropic": "anthropic",
    "autoflight": "autoflight", "905": "905",
    "entech": "entech", "sodium": "sodium", "натри": "sodium",
    "pentagon": "pentagon", "пентагон": "pentagon",
    "tinci": "tinci", "electrolyte": "electrolyte", "электролит": "electrolyte",
    "uscis": "uscis", "maven": "maven",
    "burry": "burry", "бьюрр": "burry",
    "midnight": "midnight", "airworthiness": "airworth", "годност": "airworth",
}

TIER1_SOURCES = {
    "reuters",
    "bloomberg",
    "bloomberg.com",
    "wsj",
    "financial times",
    "cnbc",
    "yahoo finance",
    "di.se",
    "dagens industri",
}


def _short_sig(card):
    raw = (card.get("short_line") or "").lower().strip()
    cleaned = re.sub(r"[^a-zа-яё0-9]+", " ", raw).strip()
    if len(cleaned) < 18:
        return None
    return f"{card.get('ticker', '')}:{cleaned}"


def _extract_tokens_from_text(text, ticker=""):
    """Извлекаем очищенные смысловые токены и канонические якоря из короткого текста."""
    blob = (text or "").lower().replace("ё", "е")
    t_low = (ticker or "").lower()
    tokens = set()
    for word in re.findall(r"[a-zа-я0-9][a-zа-я0-9.\-]{1,}", blob):
        w = word.strip(".-")
        if len(w) < 2 or w == t_low:
            continue
        if w in STORY_CONCEPT_ALIASES:
            tokens.add(STORY_CONCEPT_ALIASES[w])
            continue
        if len(w) < 3:
            continue
        # Числовые якоря (757, 15, 59, 905 и т.п.)
        if re.fullmatch(r"\d+(?:\.\d+)?[bm]?", w):
            num_core = re.sub(r"[bm]$", "", w).split(".")[0]
            if len(num_core) >= 2 and num_core not in ("10", "20", "2025", "2026", "2027"):
                tokens.add(num_core)
            continue

        mapped = None
        for prefix, canonical in STORY_CONCEPT_ALIASES.items():
            if len(prefix) >= 3 and w.startswith(prefix):
                mapped = canonical
                break
        if mapped:
            tokens.add(mapped)
            continue

        stem = w[:6] if len(w) > 6 else w
        if w in STORY_STOP_WORDS or stem in STORY_STOP_WORDS:
            continue
        tokens.add(stem)
    return tokens


def _story_tokens(card):
    """Раздельно достаём токены английского оригинала (news_key) и русской выжимки (short_line + summary)."""
    ticker = (card.get("ticker") or "").lower()
    raw_key = str(card.get("news_key") or "")
    en_title = raw_key.split(":", 1)[1] if ":" in raw_key else raw_key
    ru_head = str(card.get("short_line") or "")
    ru_full = f"{ru_head} {str(card.get('summary') or '')[:190]}"
    en_tok = _extract_tokens_from_text(en_title, ticker)
    ru_tok = _extract_tokens_from_text(ru_head, ticker)
    all_tok = en_tok | _extract_tokens_from_text(ru_full, ticker)
    return en_tok, ru_tok, all_tok


def _is_same_story(card_a, card_b, max_gap_sec=72 * 3600):
    """Определяем, пересказывают ли две карточки одного тикера одно и то же событие в пределах 72ч."""
    if (card_a.get("ticker") or "") != (card_b.get("ticker") or ""):
        return False

    # Два разных официальных документа SEC / MFN / CATL никогда не склеиваем между собой
    if card_a.get("is_official") and card_b.get("is_official"):
        return (card_a.get("news_key") or "") == (card_b.get("news_key") or "")

    # Реальный квартальный отчёт (earnings) не склеиваем с обычной новостной заметкой
    if (card_a.get("event_type") == "earnings") != (card_b.get("event_type") == "earnings"):
        return False

    ts_a = int(card_a.get("published_ts") or 0)
    ts_b = int(card_b.get("published_ts") or 0)
    if ts_a and ts_b and abs(ts_a - ts_b) > max_gap_sec:
        return False

    sig_a = _short_sig(card_a)
    if sig_a and sig_a == _short_sig(card_b):
        return True

    en_a, ru_a, all_a = _story_tokens(card_a)
    en_b, ru_b, all_b = _story_tokens(card_b)

    # 1) Сравнение чистых английских заголовков (устойчиво для любых новых историй без словарей)
    if en_a and en_b:
        en_inter = en_a & en_b
        en_min = min(len(en_a), len(en_b))
        if len(en_inter) >= 3 and (len(en_inter) / en_min) >= 0.42:
            return True
        if len(en_inter) >= 2 and en_min <= 4 and (len(en_inter) / en_min) >= 0.50:
            return True
        # Два редких смысловых якоря (например, copper+landline или settle+ag_law)
        canonical_vals = set(STORY_CONCEPT_ALIASES.values())
        if len(en_inter & canonical_vals) >= 2:
            return True

    # 2) Сравнение коротких русских заголовков
    if ru_a and ru_b:
        ru_inter = ru_a & ru_b
        if len(ru_inter) >= 3 and (len(ru_inter) / min(len(ru_a), len(ru_b))) >= 0.45:
            return True

    # 3) Общее пересечение по заголовку + выжимке (нужно минимум 4 значимых слова)
    if len(all_a) >= 4 and len(all_b) >= 4:
        all_inter = all_a & all_b
        if len(all_inter) >= 4 and (len(all_inter) / min(len(all_a), len(all_b))) >= 0.30:
            return True

    return False


def _card_quality_rank(card):
    """При выборе лучшей карточки из дублей предпочитаем официальный документ → деловые СМИ → свежесть."""
    src_low = clean_source_name(card.get("source")).lower()
    is_tier1 = 1 if src_low in TIER1_SOURCES else 0
    return (
        1 if card.get("is_official") else 0,
        1 if card.get("event_type") in ("earnings", "speech") else 0,
        is_tier1,
        int(card.get("published_ts") or 0),
        len(card.get("summary") or ""),
    )


def merge_cards_clean(fresh, old, limit):
    """Сливаем карточки без дублей (по ключу, точному short_line и смысловым токенам за 72ч) и чистим source."""
    seen_keys = set()
    by_source_ts = set()
    merged = []
    for raw_card in fresh + old:
        if not isinstance(raw_card, dict):
            continue
        card = dict(raw_card)
        card["source"] = clean_source_name(card.get("source"))
        key = card.get("news_key") or card.get("link") or card.get("summary")
        if key in seen_keys:
            continue
        pub_ts = int(card.get("published_ts") or 0)
        src_ts_key = (
            (card.get("ticker", ""), card["source"].lower(), pub_ts)
            if pub_ts > 0 and card.get("is_noise")
            else None
        )
        if src_ts_key and src_ts_key in by_source_ts:
            continue

        dup_idx = None
        for idx, prev_card in enumerate(merged):
            if _is_same_story(card, prev_card):
                dup_idx = idx
                break

        if dup_idx is not None:
            if _card_quality_rank(card) > _card_quality_rank(merged[dup_idx]):
                merged[dup_idx] = card
            seen_keys.add(key)
            continue

        seen_keys.add(key)
        if src_ts_key:
            by_source_ts.add(src_ts_key)
        merged.append(card)
    merged.sort(key=lambda c: c.get("published_ts", 0), reverse=True)
    return merged[:limit]


def sanitize_feed_cards(important_cards, noise_cards, imp_limit=35, noise_limit=18):
    """
    Проводим аудит существующих карточек:
    1) чистим имена источников ('| Cord Cutters News' -> 'Cord Cutters News'),
    2) переводим ошибочно попавшие в «Фон» важные драйверы обратно в «Важное»,
    3) убираем точные дубли в пределах 48 часов.
    """
    promoted = []
    kept_noise = []
    for raw_card in noise_cards or []:
        if not isinstance(raw_card, dict):
            continue
        card = dict(raw_card)
        card["source"] = clean_source_name(card.get("source"))
        promote, suggested_tone = should_promote_to_important(
            short_line=card.get("short_line", ""),
            summary=card.get("summary", ""),
            source=card.get("source", ""),
            link=card.get("link", ""),
            is_official=bool(card.get("is_official")),
        )
        if promote:
            card["is_noise"] = False
            if suggested_tone and (card.get("tone") or "Нейтрально") == "Нейтрально":
                card["tone"] = suggested_tone
            promoted.append(card)
        else:
            kept_noise.append(card)

    clean_important = merge_cards_clean(promoted, list(important_cards or []), imp_limit)
    clean_noise = merge_cards_clean([], kept_noise, noise_limit)
    return clean_important, clean_noise


def save_webapp_data(
    date_str,
    time_str,
    edition,
    important_flat,
    noise_entries,
    quotes,
    merge_history=True,
):
    """Сохраняем структурированную сводку, котировки и портфель в docs/data.json для Mini App."""
    os.makedirs(os.path.dirname(WEBAPP_DATA_FILE), exist_ok=True)
    now_ts = int(time.time())

    def to_card(idx, picked, ai_data, is_noise):
        company = picked["company"]
        item = picked["item"]
        return {
            "id": f"n{now_ts}_{idx}",
            "news_key": picked["news_id"],
            "company": company["name"],
            "ticker": company["ticker"],
            "currency": company.get("currency", ""),
            "group": company["group"],
            "tone": (ai_data.get("tone") if ai_data else "Нейтрально"),
            "is_noise": is_noise,
            "is_official": bool(item.get("is_official")),
            "is_top": bool(ai_data and ai_data.get("is_top") and not is_noise),
            "event_type": (ai_data.get("event_type", "news") if ai_data and not is_noise else "news"),
            "highlights": (ai_data.get("highlights", []) if ai_data and not is_noise else []),
            "short_line": (ai_data.get("short_line") if ai_data else item["title"]),
            "summary": (ai_data.get("summary") if ai_data else item["title"]),
            "source": clean_source_name(item.get("source")),
            "link": item["link"],
            "published_ts": int(item.get("timestamp") or now_ts),
            "edition_date": date_str,
        }

    new_important = []
    for idx, (picked, ai_data) in enumerate(important_flat):
        card = to_card(idx, picked, ai_data, False)
        new_important.append(card)

    new_noise = [
        to_card(1000 + idx, picked, ai_data, True)
        for idx, (picked, ai_data) in enumerate(noise_entries)
    ]

    # В обычном режиме аккуратно сохраняем историю (последние 35 событий + 18 фона),
    # прошлый блок «Ключевое сегодня», еженедельную сводку и кэш дат отчётов
    prev_data = {}
    prev_important = []
    prev_noise = []
    prev_top = []
    prev_portfolio = []
    if os.path.exists(WEBAPP_DATA_FILE):
        try:
            with open(WEBAPP_DATA_FILE, encoding="utf-8") as file:
                prev_data = json.load(file)
            if merge_history:
                prev_important = prev_data.get("important", [])
                prev_noise = prev_data.get("noise", [])
                prev_top = prev_data.get("top", [])
            prev_portfolio = prev_data.get("portfolio", [])
        except Exception:
            prev_data = {}

    important_cards = merge_cards_clean(new_important, prev_important, 35)
    noise_cards = merge_cards_clean(new_noise, prev_noise, 18)
    important_cards, noise_cards = sanitize_feed_cards(important_cards, noise_cards)

    if merge_history and important_cards:
        update_weekly_archive(important_cards)

    top_cards = build_merged_top_cards(
        new_important,
        prev_top,
        important_cards,
        date_str,
        now_ts,
        limit=3,
    )

    # Полный список всех 14 активов для вкладки «Портфель»
    news_count_by_ticker = {}
    noise_count_by_ticker = {}
    for card in important_cards:
        t = card["ticker"]
        news_count_by_ticker[t] = news_count_by_ticker.get(t, 0) + 1
    for card in noise_cards:
        t = card["ticker"]
        noise_count_by_ticker[t] = noise_count_by_ticker.get(t, 0) + 1

    earnings_map, earnings_updated_date = resolve_earnings(prev_data)
    market_context = fetch_market_context(prev_context=prev_data.get("market_context"))
    market_caps = {}
    try:
        market_caps = fetch_tradingview_market_caps(COMPANIES)
    except Exception as err:
        print(f"  Капитализация TradingView временно недоступна ({err})")
    portfolio = build_portfolio_snapshot(
        quotes,
        news_count_by_ticker,
        noise_count_by_ticker,
        prev_portfolio=prev_portfolio,
        earnings_by_ticker=earnings_map,
        market_caps=market_caps,
    )

    payload = {
        "date": date_str,
        "time": time_str,
        "tz": get_tz_label(),
        "edition": edition,
        "updated_ts": now_ts,
        "earnings_updated_date": earnings_updated_date,
        "market_context": market_context,
        "fresh_count": len(new_important),
        "fresh_noise_count": len(new_noise),
        "top": top_cards,
        "important": important_cards,
        "noise": noise_cards,
        "portfolio": portfolio,
    }
    if prev_data.get("weekly"):
        payload["weekly"] = prev_data["weekly"]

    with open(WEBAPP_DATA_FILE, "w", encoding="utf-8") as file:
        json.dump(payload, file, ensure_ascii=False, indent=2)
    return len(important_cards), len(noise_cards), market_context


def build_merged_top_cards(new_important, prev_top, important_cards, date_str, now_ts, limit=3):
    """
    Собираем до 3 главных событий для блока «Ключевое сегодня» в Mini App.
    При мелком выпуске (1–2 новости или только фон) не затираем главные события дня,
    и гарантируем, что каждая строка ведёт на существующую карточку в important_cards.
    """
    card_by_id = {c["id"]: c for c in important_cards if c.get("id")}
    card_by_key = {c["news_key"]: c for c in important_cards if c.get("news_key")}

    def resolve_card(entry):
        cid = entry.get("id")
        if cid and cid in card_by_id:
            return card_by_id[cid]
        key = entry.get("news_key")
        if key and key in card_by_key:
            return card_by_key[key]
        return None

    def to_top_entry(card):
        short = (card.get("short_line") or card.get("summary", "").split(".")[0]).strip()
        return {
            "id": card["id"],
            "news_key": card.get("news_key", ""),
            "company": card["company"],
            "ticker": card["ticker"],
            "tone": card.get("tone", "Нейтрально"),
            "is_official": bool(card.get("is_official")),
            "event_type": card.get("event_type", "news"),
            "short_line": short,
        }

    # Разбиваем кандидатов по приоритету:
    # 1) свежие главные (is_top) из этого выпуска
    # 2) сохранённые главные за последние 24 часа / сегодня
    # 3) свежие важные из этого выпуска
    # 4) более ранние главные или самые свежие важные из ленты
    fresh_top = [c for c in new_important if c.get("is_top") and c["id"] in card_by_id]
    fresh_other = [c for c in new_important if not c.get("is_top") and c["id"] in card_by_id]

    prev_recent = []
    prev_older = []
    for entry in prev_top or []:
        card = resolve_card(entry)
        if not card:
            continue
        is_recent = (
            card.get("edition_date") == date_str
            or (now_ts - int(card.get("published_ts") or 0)) <= 86400
        )
        if is_recent:
            prev_recent.append(card)
        else:
            prev_older.append(card)

    tiers = [fresh_top, prev_recent, fresh_other, prev_older, important_cards]

    picked = []
    used_ids = set()
    used_tickers = set()
    used_groups = set()

    # Проход 1: стараемся взять из разных секторов и разных компаний
    for tier in tiers:
        for card in tier:
            cid = card["id"]
            if cid in used_ids or card["ticker"] in used_tickers:
                continue
            if card.get("group") in used_groups:
                continue
            picked.append(card)
            used_ids.add(cid)
            used_tickers.add(card["ticker"])
            if card.get("group"):
                used_groups.add(card["group"])
            if len(picked) == limit:
                return [to_top_entry(c) for c in picked]

    # Проход 2: если секторов не хватило — добираем до 3 из разных компаний
    for tier in tiers:
        for card in tier:
            cid = card["id"]
            if cid in used_ids or card["ticker"] in used_tickers:
                continue
            picked.append(card)
            used_ids.add(cid)
            used_tickers.add(card["ticker"])
            if len(picked) == limit:
                return [to_top_entry(c) for c in picked]

    # Проход 3: если компаний меньше 3 — добираем любые оставшиеся уникальные карточки
    for tier in tiers:
        for card in tier:
            cid = card["id"]
            if cid in used_ids:
                continue
            picked.append(card)
            used_ids.add(cid)
            if len(picked) == limit:
                return [to_top_entry(c) for c in picked]

    return [to_top_entry(c) for c in picked]


def resolve_earnings(prev_data, force=False):
    """Возвращаем (словарь дат отчётов по тикерам, дата обновления YYYY-MM-DD); обновляем 1 раз в день."""
    today = datetime.now(TIMEZONE).date()
    prev_portfolio = (prev_data or {}).get("portfolio") or []
    prev_by_ticker = {
        item.get("ticker"): item.get("earnings")
        for item in prev_portfolio
        if item.get("ticker")
    }

    if force or needs_earnings_refresh(prev_data, COMPANIES, today=today):
        fresh = fetch_all_earnings(COMPANIES, prev_by_ticker=prev_by_ticker, today=today)
        return fresh, today.isoformat()

    cleaned = {}
    for company in COMPANIES:
        ticker = company["ticker"]
        ev = prev_by_ticker.get(ticker)
        if isinstance(ev, dict) and ev.get("date"):
            try:
                if date.fromisoformat(ev["date"]) >= today:
                    cleaned[ticker] = ev
                    continue
            except ValueError:
                pass
        cleaned[ticker] = None
    return cleaned, (prev_data or {}).get("earnings_updated_date") or today.isoformat()


def build_portfolio_snapshot(
    quotes,
    news_counts,
    noise_counts,
    prev_portfolio=None,
    earnings_by_ticker=None,
    market_caps=None,
):
    """Собираем массив из 14 компаний; если биржа временно не ответила — сохраняем прошлую котировку."""
    prev_by_ticker = {item.get("ticker"): item for item in (prev_portfolio or [])}
    earnings_map = earnings_by_ticker if earnings_by_ticker is not None else {}
    caps_map = market_caps if market_caps is not None else {}
    portfolio = []
    for company in COMPANIES:
        ticker = company["ticker"]
        q = quotes.get(ticker) or {}
        prev = prev_by_ticker.get(ticker) or {}
        use_prev = q.get("price") is None and prev.get("price") is not None
        src = prev if use_prev else q
        earnings = earnings_map[ticker] if ticker in earnings_map else prev.get("earnings")
        mcap_usd = caps_map.get(ticker)
        if mcap_usd is None:
            mcap_usd = prev.get("market_cap_usd")
        price_val = src.get("price")
        currency = company.get("currency", "$")
        portfolio.append(
            {
                "ticker": ticker,
                "name": company["name"],
                "group": company["group"],
                "sector_note": company.get("sector_note", ""),
                "profile": company.get("profile", ""),
                "currency": currency,
                "exchange": src.get("exchange", ""),
                "market_ts": src.get("market_ts"),
                "trading_start": src.get("trading_start"),
                "trading_end": src.get("trading_end"),
                "price": price_val,
                "change_pct": src.get("change_pct"),
                "low_52w": src.get("low_52w"),
                "high_52w": src.get("high_52w"),
                "volume": src.get("volume"),
                "avg_volume_20d": src.get("avg_volume_20d"),
                "volume_ratio": src.get("volume_ratio"),
                "volume_partial": bool(src.get("volume_partial")),
                "volume_signal": src.get("volume_signal", ""),
                "turnover": src.get("turnover"),
                "market_cap_usd": mcap_usd,
                "cap_tier": classify_market_cap(mcap_usd),
                "price_risk": classify_price_risk(currency, price_val),
                "sparkline": src.get("sparkline", []),
                "history": src.get("history", []),
                "earnings": earnings,
                "news_count": news_counts.get(ticker, 0),
                "noise_count": noise_counts.get(ticker, 0),
            }
        )
    return portfolio


def load_env():
    """Читаем ключи из системных переменных (для GitHub) и файла .env (на Mac)."""
    env = dict(os.environ)
    if os.path.exists(".env"):
        with open(".env", encoding="utf-8") as file:
            for line in file:
                line = line.strip()
                if "=" in line and not line.startswith("#"):
                    key, value = line.split("=", 1)
                    env[key.strip()] = value.strip().strip('"').strip("'")
    return env


def normalize_news_id(ticker, title, source=""):
    """Нормализуем ключ новости: убираем хвост '- Источник' и разницу кавычек, чтобы ловить репосты."""
    text = (title or "").strip()
    src = (source or "").strip()
    if src and text.lower().endswith(f" - {src.lower()}"):
        text = text[: -(len(src) + 3)]
    elif " - " in text:
        head, tail = text.rsplit(" - ", 1)
        if len(head) >= 20 and len(tail) <= 45:
            text = head
    text = text.lower()
    text = text.replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"')
    text = re.sub(r"\s+", " ", text).strip()
    return f"{ticker}:{text}"


def load_seen():
    """Загружаем память новостей в хронологическом порядке (dict сохраняет порядок добавления)."""
    if not os.path.exists(SEEN_FILE):
        return {}
    with open(SEEN_FILE, encoding="utf-8") as file:
        data = json.load(file)
    return dict.fromkeys(data)


def save_seen(seen):
    """Сохраняем последние MAX_SEEN_ITEMS записей по порядку добавления (без алфавитной обрезки)."""
    trimmed = list(seen.keys())[-MAX_SEEN_ITEMS:]
    with open(SEEN_FILE, "w", encoding="utf-8") as file:
        json.dump(trimmed, file, ensure_ascii=False, indent=2)


def is_quiet_hours():
    """Проверяем тихий ночной режим по времени Стокгольма (22:00–08:30)."""
    now = datetime.now(TIMEZONE)
    if now.hour >= QUIET_START_HOUR:
        return True
    if now.hour < QUIET_END_HOUR or (now.hour == QUIET_END_HOUR and now.minute < QUIET_END_MINUTE):
        return True
    return False


def clean_html(raw_text):
    """Убираем HTML-теги из короткого описания новости."""
    no_tags = re.sub(r"<[^>]+>", " ", raw_text or "")
    return re.sub(r"\s+", " ", html.unescape(no_tags)).strip()


DOMAIN_SOURCE_LABELS = {
    "finance.yahoo.com": "Yahoo Finance",
    "reuters.com": "Reuters",
    "bloomberg.com": "Bloomberg",
    "wsj.com": "WSJ",
    "cnbc.com": "CNBC",
    "barrons.com": "Barron's",
    "marketwatch.com": "MarketWatch",
    "fool.com": "The Motley Fool",
    "trefis.com": "Trefis",
    "247wallst.com": "24/7 Wall St.",
    "investing.com": "Investing.com",
    "seekingalpha.com": "Seeking Alpha",
    "benzinga.com": "Benzinga",
    "tipranks.com": "TipRanks",
    "globenewswire.com": "GlobeNewswire",
    "businesswire.com": "Business Wire",
    "prnewswire.com": "PR Newswire",
    "accesswire.com": "ACCESSWIRE",
    "theglobeandmail.com": "The Globe and Mail",
    "tikr.com": "TIKR",
    "gurufocus.com": "GuruFocus",
}


def clean_direct_url(url):
    """Убираем лишние RSS-параметры слежения (?.tsrc=rss, utm_*), оставляя чистую прямую ссылку."""
    try:
        parts = urllib.parse.urlsplit(url)
        if not parts.query:
            return url
        kept = [
            (k, v)
            for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=False)
            if k.lower() not in (".tsrc", "yptr", "guccounter") and not k.lower().startswith("utm_")
        ]
        new_query = urllib.parse.urlencode(kept)
        return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, new_query, parts.fragment))
    except Exception:
        return url


LOW_SIGNAL_DOMAINS = {
    "trefis.com",
    "fool.com",
    "247wallst.com",
    "zacks.com",
    "simplywall.st",
    "insidermonkey.com",
    "tikr.com",
    "stocktwits.com",
}


def matches_must_have(title_lower, must_have):
    """Проверяем упоминание компании по границам слова (чтобы 'xtend' не ловил 'extend', а 'archer' — 'researcher')."""
    for word in must_have or ():
        w = (word or "").strip().lower()
        if not w:
            continue
        if re.search(r"(?<![a-z0-9])" + re.escape(w) + r"(?![a-z0-9])", title_lower):
            return True
    return False


def is_low_signal_url(url):
    """Определяем блоговые/оценочные площадки (Trefis, Motley Fool и др.), чтобы не вытесняли реальные новости."""
    try:
        host = (urllib.parse.urlsplit(url).netloc or "").lower()
        if host.startswith("www."):
            host = host[4:]
        return any(host == d or host.endswith("." + d) for d in LOW_SIGNAL_DOMAINS)
    except Exception:
        return False


def source_label_from_url(url):
    """Превращаем домен прямой ссылки в аккуратное название издания."""
    try:
        host = (urllib.parse.urlsplit(url).netloc or "").lower()
        if host.startswith("www."):
            host = host[4:]
        if host in DOMAIN_SOURCE_LABELS:
            return DOMAIN_SOURCE_LABELS[host]
        for domain, label in DOMAIN_SOURCE_LABELS.items():
            if host.endswith("." + domain):
                return label
        return host or "Источник"
    except Exception:
        return "Источник"


def fetch_yahoo_rss(company, max_age_days=7):
    """Забираем свежие новости с ПРЯМЫМИ ссылками через Yahoo Finance RSS (без редиректа Google News)."""
    symbol = company.get("quote_symbol") or company["ticker"]
    url = f"https://feeds.finance.yahoo.com/rss/2.0/headline?s={urllib.parse.quote(symbol)}&region=US&lang=en-US"
    request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})

    raw_xml = None
    for attempt in range(2):
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                raw_xml = response.read()
            break
        except Exception:
            if attempt == 0:
                time.sleep(1.5)
                continue
            return []

    try:
        root = ET.fromstring(raw_xml)
    except Exception:
        return []

    cutoff_ts = time.time() - max_age_days * 86400
    news = []
    seen_norm = set()

    for item in root.findall("./channel/item"):
        title = (item.findtext("title") or "").strip()
        raw_link = (item.findtext("link") or "").strip()
        pub_date = (item.findtext("pubDate") or "").strip()
        snippet = clean_html(item.findtext("description"))[:320]

        if not title or not raw_link:
            continue
        title_lower = title.lower()
        if not matches_must_have(title_lower, company["must_have"]):
            continue
        if any(bad in title_lower for bad in SKIP_PHRASES):
            continue

        try:
            timestamp = email.utils.parsedate_to_datetime(pub_date).timestamp()
        except Exception:
            timestamp = 0.0
        if timestamp < cutoff_ts:
            continue

        link = clean_direct_url(raw_link)
        source = source_label_from_url(link)
        norm_key = normalize_news_id(company["ticker"], title, source)
        if norm_key in seen_norm:
            continue
        seen_norm.add(norm_key)

        news.append(
            {
                "title": title,
                "link": link,
                "source": source,
                "snippet": snippet or title,
                "timestamp": timestamp,
                "is_direct": True,
            }
        )

    news.sort(key=lambda x: x["timestamp"], reverse=True)
    return news


def _fetch_google_rss_feed(query_text, hl="en-US", gl="US", ceid="US:en"):
    """Загружаем одну ленту Google News RSS для выбранного языка/региона (с повтором при 429)."""
    query = urllib.parse.quote(query_text)
    url = f"https://news.google.com/rss/search?q={query}&hl={hl}&gl={gl}&ceid={ceid}"
    request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})

    raw_xml = None
    for attempt in range(3):
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                raw_xml = response.read()
            break
        except urllib.error.HTTPError as err:
            if err.code == 429 and attempt < 2:
                time.sleep(2 * (attempt + 1))
                continue
            raise
        except Exception:
            if attempt < 2:
                time.sleep(2)
                continue
            raise

    return ET.fromstring(raw_xml)


def fetch_news(company, window="when:7d"):
    """Ищем свежие новости по компании через Google News RSS (поддерживает EN + SE для шведских бумаг)."""
    feeds = company.get("feeds") or [{"hl": "en-US", "gl": "US", "ceid": "US:en"}]
    query_text = f"{company['query']} {window}".strip() if window else company["query"]

    news = []
    seen_norm_keys = set()
    last_error = None
    ok_feeds = 0

    for idx, feed in enumerate(feeds):
        if idx > 0:
            time.sleep(0.35)
        try:
            root = _fetch_google_rss_feed(
                query_text,
                hl=feed.get("hl", "en-US"),
                gl=feed.get("gl", "US"),
                ceid=feed.get("ceid", "US:en"),
            )
            ok_feeds += 1
        except Exception as err:
            last_error = err
            continue

        for item in root.findall("./channel/item"):
            title = (item.findtext("title") or "").strip()
            link = (item.findtext("link") or "").strip()
            pub_date = (item.findtext("pubDate") or "").strip()
            source = (item.findtext("source") or "").strip(" |-·•")
            snippet = clean_html(item.findtext("description"))[:180]

            title_lower = title.lower()
            if not matches_must_have(title_lower, company["must_have"]):
                continue
            if any(bad in title_lower for bad in SKIP_PHRASES):
                continue

            norm_key = normalize_news_id(company["ticker"], title, source)
            if norm_key in seen_norm_keys:
                continue
            seen_norm_keys.add(norm_key)

            try:
                timestamp = email.utils.parsedate_to_datetime(pub_date).timestamp()
            except Exception:
                timestamp = 0

            news.append(
                {
                    "title": title,
                    "link": link,
                    "source": source,
                    "snippet": snippet,
                    "timestamp": timestamp,
                }
            )

    if ok_feeds == 0 and last_error is not None:
        raise last_error

    news.sort(key=lambda x: x["timestamp"], reverse=True)
    return news


def send_telegram(token, chat_id, blocks, webapp_url=None):
    """Отправляем сообщение в Telegram (с опциональной кнопкой Mini App под последним блоком)."""
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    chunks = pack_blocks(blocks, 3500)
    for idx, chunk in enumerate(chunks):
        body = {
            "chat_id": chat_id,
            "text": chunk,
            "parse_mode": "HTML",
            "disable_web_page_preview": "true",
        }
        if webapp_url and idx == len(chunks) - 1:
            body["reply_markup"] = json.dumps(
                {
                    "inline_keyboard": [
                        [
                            {
                                "text": "◆ Открыть VectorNews",
                                "web_app": {"url": webapp_url},
                            }
                        ]
                    ]
                },
                ensure_ascii=False,
            )

        payload = urllib.parse.urlencode(body).encode("utf-8")
        for attempt in range(3):
            try:
                request = urllib.request.Request(url, data=payload)
                urllib.request.urlopen(request, timeout=30)
                break
            except Exception:
                if attempt < 2:
                    print("  Telegram долго отвечает, пробую ещё раз...")
                    time.sleep(2)
                    continue
                raise


def send_telegram_many(token, chat_ids, blocks, webapp_url=None):
    """Изолированная отправка всем получателям: сбой у одного чата не ломает доставку остальным и сохранение памяти."""
    delivered = 0
    for idx, chat_id in enumerate(chat_ids, 1):
        try:
            send_telegram(token, chat_id, blocks, webapp_url=webapp_url)
            delivered += 1
        except Exception as err:
            print(f"  Не удалось отправить получателю #{idx} ({err})")
    return delivered


def pack_blocks(blocks, limit):
    """Склеиваем блоки в сообщения длиной до limit символов, не разрывая блок пополам."""
    parts = []
    current = ""
    for block in blocks:
        if len(current) + len(block) + 2 > limit and current:
            parts.append(current)
            current = block
        else:
            current = f"{current}\n\n{block}" if current else block
    if current:
        parts.append(current)
    return parts


def format_tone(tone_raw):
    """Добавляем цветной кружок к оценке события."""
    low = (tone_raw or "").lower()
    for key, label in TONE_ICONS.items():
        if key in low:
            return label
    return "⚪ Нейтрально"


def format_tone_dot(tone_raw):
    """Возвращает только цветной кружок для компактного верхнего блока."""
    low = (tone_raw or "").lower()
    for key, dot in TONE_DOTS.items():
        if key in low:
            return dot
    return "⚪"


def update_weekly_archive(cards):
    """Пополняем 14-дневный архив важных событий, чтобы воскресная сводка видела всю неделю без обрезки."""
    existing = []
    if os.path.exists(WEEKLY_ARCHIVE_FILE):
        try:
            with open(WEEKLY_ARCHIVE_FILE, encoding="utf-8") as file:
                loaded = json.load(file)
                if isinstance(loaded, list):
                    existing = loaded
        except Exception:
            existing = []

    cutoff_ts = int(time.time()) - WEEKLY_ARCHIVE_DAYS * 86400
    compact_keys = (
        "news_key",
        "ticker",
        "company",
        "group",
        "tone",
        "is_official",
        "is_top",
        "event_type",
        "short_line",
        "summary",
        "source",
        "link",
        "published_ts",
        "edition_date",
    )

    raw_pool = []
    for card in list(cards or []) + existing:
        if not isinstance(card, dict) or card.get("is_noise"):
            continue
        ts = int(card.get("published_ts") or 0)
        if ts and ts < cutoff_ts:
            continue
        raw_pool.append(card)

    deduped = merge_cards_clean([], raw_pool, MAX_WEEKLY_ARCHIVE)
    compact = [
        {k: card.get(k) for k in compact_keys if card.get(k) is not None}
        for card in deduped
    ]
    with open(WEEKLY_ARCHIVE_FILE, "w", encoding="utf-8") as file:
        json.dump(compact, file, ensure_ascii=False, indent=2)


def _format_price_text(price, currency):
    if price is None:
        return "—"
    val = float(price)
    decimals = 3 if val < 2 else 2
    formatted = f"{val:.{decimals}f}"
    if currency == "$":
        return f"${formatted}"
    if currency == "€":
        return f"€{formatted}"
    if currency == "kr":
        return f"{formatted} kr"
    return f"{formatted} {currency}".strip()


def _format_date_ru_short(d):
    return f"{d.day} {MONTHS_SHORT_RU[d.month]}"


def _format_period_ru(start_date, end_date):
    if start_date == end_date:
        return f"{start_date.day} {MONTHS_RU[start_date.month]}"
    if start_date.month == end_date.month:
        return f"{start_date.day}–{end_date.day} {MONTHS_RU[end_date.month]}"
    return f"{_format_date_ru_short(start_date)} — {_format_date_ru_short(end_date)}"


def get_week_bounds(portfolio, now=None):
    """
    Определяем границы отчётной недели по времени Стокгольма:
    - в воскресенье (и в будни): с понедельника текущей недели до сегодня;
    - в понедельник до начала торгов (если нет ни одной свежей точки за понедельник): прошлая завершённая неделя.
    """
    current = now or datetime.now(TIMEZONE)
    today = current.date()
    week_monday = today - timedelta(days=today.weekday())
    week_end = today

    if today.weekday() == 0:
        has_monday_trade = False
        for asset in portfolio or []:
            for pt in asset.get("history") or []:
                if datetime.fromtimestamp(int(pt[0]), tz=TIMEZONE).date() >= week_monday:
                    has_monday_trade = True
                    break
            if has_monday_trade:
                break
        if not has_monday_trade:
            week_monday = week_monday - timedelta(days=7)
            week_end = week_monday + timedelta(days=6)

    iso = week_monday.isocalendar()
    week_id = f"{iso.year}-W{iso.week:02d}"
    return week_monday, week_end, week_id


def compute_weekly_movers(portfolio, week_monday, week_end):
    """
    100% точный расчёт недельной доходности (close-to-close) строго на Python:
    база — последнее закрытие СТРОГО до понедельника этой недели (учитывает праздничные дни!);
    финал — последнее закрытие внутри [week_monday, week_end].
    """
    movers = []
    for asset in portfolio or []:
        history = asset.get("history") or []
        by_day = {}
        for pt in history:
            if not isinstance(pt, (list, tuple)) or len(pt) < 2 or pt[1] is None:
                continue
            ts = int(pt[0])
            price = float(pt[1])
            d = datetime.fromtimestamp(ts, tz=TIMEZONE).date()
            if d not in by_day or ts >= by_day[d][0]:
                by_day[d] = (ts, price)

        ordered_days = sorted(by_day.keys())
        base_days = [d for d in ordered_days if d < week_monday]
        week_days = [d for d in ordered_days if week_monday <= d <= week_end]

        if not base_days or not week_days:
            continue

        base_day = base_days[-1]
        end_day = week_days[-1]
        base_price = by_day[base_day][1]
        end_price = by_day[end_day][1]
        if base_price <= 0:
            continue

        week_pct = round((end_price - base_price) / base_price * 100.0, 2)
        movers.append(
            {
                "ticker": asset["ticker"],
                "name": asset["name"],
                "group": asset.get("group", ""),
                "currency": asset.get("currency", "$"),
                "price": round(end_price, 4),
                "base_price": round(base_price, 4),
                "base_date": base_day.isoformat(),
                "end_date": end_day.isoformat(),
                "week_pct": week_pct,
            }
        )

    up_items = sorted([m for m in movers if m["week_pct"] > 0.05], key=lambda x: x["week_pct"], reverse=True)
    down_items = sorted([m for m in movers if m["week_pct"] < -0.05], key=lambda x: x["week_pct"])
    flat_items = [m for m in movers if -0.05 <= m["week_pct"] <= 0.05]

    return {
        "movers": movers,
        "top_gainers": up_items[:3],
        "top_losers": down_items[:3],
        "up_count": len(up_items),
        "down_count": len(down_items),
        "flat_count": len(flat_items),
        "tracked_count": len(movers),
    }


def collect_week_important_events(data, week_monday, week_end):
    """Собираем все важные события недели из weekly_archive.json и docs/data.json без повторов."""
    start_dt = datetime(week_monday.year, week_monday.month, week_monday.day, 0, 0, tzinfo=TIMEZONE)
    end_dt = datetime(week_end.year, week_end.month, week_end.day, 23, 59, 59, tzinfo=TIMEZONE)
    start_ts = int(start_dt.timestamp())
    end_ts = int(end_dt.timestamp())

    pool = []
    if os.path.exists(WEEKLY_ARCHIVE_FILE):
        try:
            with open(WEEKLY_ARCHIVE_FILE, encoding="utf-8") as file:
                loaded = json.load(file)
                if isinstance(loaded, list):
                    pool.extend(loaded)
        except Exception:
            pass
    pool.extend((data or {}).get("important") or [])

    events = []
    seen_keys = set()
    for card in pool:
        if not isinstance(card, dict) or card.get("is_noise"):
            continue
        ts = int(card.get("published_ts") or 0)
        if ts < start_ts or ts > end_ts:
            continue
        key = card.get("news_key") or card.get("link") or card.get("summary")
        if not key or key in seen_keys:
            continue
        seen_keys.add(key)
        events.append(card)

    events.sort(key=lambda c: c.get("published_ts", 0), reverse=True)
    return events


def collect_upcoming_earnings(portfolio, ref_date, days=14):
    """Находим компании портфеля, у которых отчёт запланирован в ближайшие days дней."""
    upcoming = []
    for asset in portfolio or []:
        ev = asset.get("earnings")
        if not isinstance(ev, dict) or not ev.get("date"):
            continue
        try:
            ev_date = date.fromisoformat(ev["date"])
        except ValueError:
            continue
        delta = (ev_date - ref_date).days
        if 0 <= delta <= days:
            upcoming.append(
                {
                    "ticker": asset["ticker"],
                    "name": asset["name"],
                    "date": ev["date"],
                    "date_ru": _format_date_ru_short(ev_date),
                    "days_left": delta,
                    "confirmed": bool(ev.get("confirmed")),
                    "session": ev.get("session", ""),
                    "period": ev.get("period", ""),
                    "source": ev.get("source", ""),
                }
            )
    upcoming.sort(key=lambda x: (x["date"], x["ticker"]))
    return upcoming


def _fallback_weekly_selection(events, mover_stats, limit=5):
    """Запасной отбор 3–5 главных сюжетов недели строго в Python (если ИИ недоступен)."""
    def priority(card):
        return (
            1 if card.get("is_official") else 0,
            1 if card.get("event_type") in ("earnings", "speech") else 0,
            1 if card.get("is_top") else 0,
            int(card.get("published_ts") or 0),
        )

    ranked = sorted(events, key=priority, reverse=True)
    chosen = []
    used_tickers = set()
    used_keys = set()

    for card in ranked:
        ticker = card.get("ticker", "")
        key = card.get("news_key") or card.get("link")
        if ticker in used_tickers or key in used_keys:
            continue
        chosen.append(card)
        used_tickers.add(ticker)
        used_keys.add(key)
        if len(chosen) >= limit:
            break

    if len(chosen) < limit:
        for card in ranked:
            key = card.get("news_key") or card.get("link")
            if key in used_keys:
                continue
            chosen.append(card)
            used_keys.add(key)
            if len(chosen) >= limit:
                break

    key_events = []
    for card in chosen:
        short = (card.get("short_line") or card.get("summary", "").split(".")[0]).strip().rstrip(".")
        key_events.append(
            {
                "ticker": card["ticker"],
                "company": card["company"],
                "group": card.get("group", ""),
                "tone": card.get("tone", "Нейтрально"),
                "is_official": bool(card.get("is_official")),
                "event_type": card.get("event_type", "news"),
                "headline": short,
                "why_it_matters": card.get("summary", ""),
                "source": card.get("source", "Источник"),
                "link": card.get("link", ""),
                "published_ts": int(card.get("published_ts") or 0),
            }
        )

    overview = (
        f"За период в плюсе {mover_stats['up_count']} из {mover_stats['tracked_count']} бумаг, "
        f"в минусе — {mover_stats['down_count']}. "
        f"Зафиксировано {len(events)} важных событий по компаниям портфеля."
    )
    return overview, key_events


def build_weekly_digest(data, env, now=None):
    """
    Гибридная сборка недельной сводки:
    - 100% точные цифры, лидеры, счётчики и календарь отчётов считает Python;
    - 1 лёгкий запрос к ИИ убирает междневные повторы и формулирует 2-строчное резюме;
    - при сбое ИИ автоматически срабатывает запасной режим на Python.
    """
    current = now or datetime.now(TIMEZONE)
    portfolio = (data or {}).get("portfolio") or []
    week_monday, week_end, week_id = get_week_bounds(portfolio, now=current)
    period_label = _format_period_ru(week_monday, week_end)

    mover_stats = compute_weekly_movers(portfolio, week_monday, week_end)
    weekly_benchmarks = compute_weekly_benchmarks(
        (data or {}).get("market_context"), week_monday, week_end
    )
    week_events = collect_week_important_events(data, week_monday, week_end)
    upcoming_earnings = collect_upcoming_earnings(portfolio, current.date(), days=14)

    pos_c = neu_c = risk_c = official_c = earnings_c = 0
    for ev in week_events:
        dot = format_tone_dot(ev.get("tone"))
        if dot == "🟢":
            pos_c += 1
        elif dot == "🔴":
            risk_c += 1
        else:
            neu_c += 1
        if ev.get("is_official"):
            official_c += 1
        if ev.get("event_type") == "earnings":
            earnings_c += 1

    news_stats = {
        "total_important": len(week_events),
        "pos": pos_c,
        "neu": neu_c,
        "risk": risk_c,
        "official_count": official_c,
        "earnings_count": earnings_c,
    }

    # Готовим до 40 самых приоритетных событий недели для 1 компактного запроса в ИИ
    prioritized_for_ai = sorted(
        week_events,
        key=lambda c: (
            1 if c.get("is_official") else 0,
            1 if c.get("event_type") in ("earnings", "speech") else 0,
            1 if c.get("is_top") else 0,
            int(c.get("published_ts") or 0),
        ),
        reverse=True,
    )[:40]

    events_by_id = {idx: ev for idx, ev in enumerate(prioritized_for_ai)}
    ai_events_input = [
        {
            "id": idx,
            "ticker": ev["ticker"],
            "company": ev["company"],
            "tone": ev.get("tone", "Нейтрально"),
            "is_official": bool(ev.get("is_official")),
            "event_type": ev.get("event_type", "news"),
            "short_line": ev.get("short_line", ""),
            "summary": (ev.get("summary") or "")[:220],
        }
        for idx, ev in events_by_id.items()
    ]

    overview = ""
    key_events = []
    used_model = None

    if ai_events_input:
        ai_payload = {
            "period": period_label,
            "portfolio_stats": {
                "tracked": mover_stats["tracked_count"],
                "up": mover_stats["up_count"],
                "down": mover_stats["down_count"],
                "flat": mover_stats["flat_count"],
                "top_gainers": [
                    {"ticker": m["ticker"], "name": m["name"], "week_pct": m["week_pct"]}
                    for m in mover_stats["top_gainers"]
                ],
                "top_losers": [
                    {"ticker": m["ticker"], "name": m["name"], "week_pct": m["week_pct"]}
                    for m in mover_stats["top_losers"]
                ],
            },
            "market_benchmarks": [
                {"label": b["label"], "price": b["price"], "week_pct": b["week_pct"]}
                for b in weekly_benchmarks
            ],
            "events": ai_events_input,
        }
        try:
            ai_res, used_model = summarize_weekly_digest(ai_payload, env)
            overview = ai_res.get("overview", "").strip()
            for picked in ai_res.get("key_events") or []:
                ev = events_by_id.get(picked.get("pick_id"))
                if not ev:
                    continue
                headline = picked.get("headline") or ev.get("short_line") or ev.get("summary", "").split(".")[0]
                why = picked.get("why_it_matters") or ev.get("summary", "")
                key_events.append(
                    {
                        "ticker": ev["ticker"],
                        "company": ev["company"],
                        "group": ev.get("group", ""),
                        "tone": ev.get("tone", "Нейтрально"),
                        "is_official": bool(ev.get("is_official")),
                        "event_type": ev.get("event_type", "news"),
                        "headline": headline.strip().rstrip("."),
                        "why_it_matters": why.strip(),
                        "source": ev.get("source", "Источник"),
                        "link": ev.get("link", ""),
                        "published_ts": int(ev.get("published_ts") or 0),
                    }
                )
            print(f"Недельный дайджест собран через: {used_model}")
        except Exception as err:
            print(f"ИИ для недельного дайджеста недоступен ({err}) — использую точный режим Python.")

    if not overview or (week_events and not key_events):
        fb_overview, fb_events = _fallback_weekly_selection(week_events, mover_stats, limit=5)
        if not overview:
            overview = fb_overview
        if not key_events:
            key_events = fb_events

    return {
        "week_id": week_id,
        "period_label": period_label,
        "start_date": week_monday.isoformat(),
        "end_date": week_end.isoformat(),
        "generated_ts": int(current.timestamp()),
        "generated_time": current.strftime("%H:%M"),
        "tz": get_tz_label(current),
        "overview": overview,
        "top_gainers": mover_stats["top_gainers"],
        "top_losers": mover_stats["top_losers"],
        "up_count": mover_stats["up_count"],
        "down_count": mover_stats["down_count"],
        "flat_count": mover_stats["flat_count"],
        "tracked_count": mover_stats["tracked_count"],
        "benchmarks": weekly_benchmarks,
        "news_stats": news_stats,
        "key_events": key_events,
        "upcoming_earnings": upcoming_earnings,
        "ai_model": used_model or "Python",
        "sent": False,
    }


def format_weekly_telegram_blocks(weekly):
    """Формируем чистое, солидное воскресное сообщение для Telegram."""
    blocks = [
        f"<b>VECTORNEWS · ИТОГИ НЕДЕЛИ</b>\n"
        f"<i>{html.escape(weekly['period_label'])} · {weekly['generated_time']} (Стокгольм)</i>"
    ]

    if weekly.get("overview"):
        blocks.append(f"<blockquote>{html.escape(weekly['overview'])}</blockquote>")

    mover_lines = [f"<b>Динамика портфеля ({weekly['tracked_count']} бумаг)</b>"]
    if weekly.get("top_gainers"):
        mover_lines.append("📈 <b>Лидеры роста:</b>")
        for m in weekly["top_gainers"]:
            price_txt = _format_price_text(m["price"], m["currency"])
            mover_lines.append(
                f"· <code>{m['ticker']}</code> <b>{m['week_pct']:+.2f}%</b> ({html.escape(price_txt)})"
            )
    if weekly.get("top_losers"):
        mover_lines.append("📉 <b>Лидеры снижения:</b>")
        for m in weekly["top_losers"]:
            price_txt = _format_price_text(m["price"], m["currency"])
            mover_lines.append(
                f"· <code>{m['ticker']}</code> <b>{m['week_pct']:+.2f}%</b> ({html.escape(price_txt)})"
            )

    ns = weekly.get("news_stats") or {}
    mover_lines.append(
        f"В плюсе: <b>{weekly['up_count']}</b> · в минусе: <b>{weekly['down_count']}</b>"
        + (f" · без изм.: {weekly['flat_count']}" if weekly.get("flat_count") else "")
    )
    mover_lines.append(
        f"Событий за неделю: <b>{ns.get('total_important', 0)}</b> "
        f"(🟢 {ns.get('pos', 0)} · ⚪ {ns.get('neu', 0)} · 🔴 {ns.get('risk', 0)})"
    )
    bench_line = format_market_line_telegram(
        weekly.get("benchmarks"), pct_key="week_pct", prefix="Ориентиры недели"
    )
    if bench_line:
        mover_lines.append(f"<i>{html.escape(bench_line)}</i>")
    blocks.append("\n".join(mover_lines))

    key_events = weekly.get("key_events") or []
    if key_events:
        ev_lines = ["<b>Главные сюжеты недели</b>"]
        for idx, ev in enumerate(key_events, 1):
            dot = format_tone_dot(ev.get("tone"))
            off_mark = "🏛 " if ev.get("is_official") else ""
            ev_type = ev.get("event_type", "news")
            ev_mark = "📊 " if ev_type == "earnings" else ("🎙 " if ev_type == "speech" else "")
            src_name = html.escape(ev.get("source") or "Источник")
            link = html.escape(ev.get("link") or "", quote=True)
            link_part = f' (<a href="{link}">{src_name}</a>)' if link else ""
            why = (ev.get("why_it_matters") or "").strip()
            headline = (ev.get("headline") or "").strip()
            line = (
                f"{idx}. {dot} {off_mark}{ev_mark}<code>{ev['ticker']}</code> — "
                f"<b>{html.escape(headline)}</b>{link_part}"
            )
            if why and why.lower().rstrip(".") != headline.lower().rstrip("."):
                line += f"\n   <i>{html.escape(why)}</i>"
            ev_lines.append(line)
        blocks.append("\n".join(ev_lines))

    upcoming = weekly.get("upcoming_earnings") or []
    if upcoming:
        up_lines = ["📅 <b>Отчёты в ближайшие 14 дней</b>"]
        for item in upcoming:
            prefix = "" if item.get("confirmed") else "≈ "
            tail = (
                f" ({html.escape(item['session'])})"
                if item.get("confirmed") and item.get("session")
                else (" (ориент.)" if not item.get("confirmed") else "")
            )
            up_lines.append(
                f"· <code>{item['ticker']}</code> ({html.escape(item['name'])}) — "
                f"<b>{prefix}{html.escape(item['date_ru'])}</b>{tail}"
            )
        blocks.append("\n".join(up_lines))

    blocks.append("<i>Сводка носит информационный характер и не является финансовым советом.</i>")
    return blocks


def run_weekly_digest(send_telegram_flag=True, scheduled_mode=False, force_mode=False):
    """Обновляем котировки и календарь отчётов, собираем недельную сводку и (если нужно) шлём в Telegram."""
    now = datetime.now(TIMEZONE)
    prev_data = {}
    if os.path.exists(WEBAPP_DATA_FILE):
        with open(WEBAPP_DATA_FILE, encoding="utf-8") as file:
            prev_data = json.load(file)

    prev_portfolio = prev_data.get("portfolio") or []
    _, _, current_week_id = get_week_bounds(prev_portfolio, now=now)

    prev_weekly = prev_data.get("weekly") or {}
    if scheduled_mode and not force_mode:
        if prev_weekly.get("week_id") == current_week_id and prev_weekly.get("sent"):
            print(f"Недельная сводка за {current_week_id} уже отправлена ранее — пропускаю повтор.")
            return

    # Подтягиваем свежие котировки (100% актуальные закрытия пятницы), бенчмарки, капитализацию и календарь отчётов
    quotes = fetch_all_quotes()
    earnings_map, earnings_updated_date = resolve_earnings(prev_data, force=True)
    market_context = fetch_market_context(prev_context=prev_data.get("market_context"))
    market_caps = {}
    try:
        market_caps = fetch_tradingview_market_caps(COMPANIES)
    except Exception as err:
        print(f"  Капитализация TradingView временно недоступна ({err})")

    clean_important, clean_noise = sanitize_feed_cards(
        prev_data.get("important", []),
        prev_data.get("noise", []),
    )
    prev_data["important"] = clean_important
    prev_data["noise"] = clean_noise

    date_str, time_str, edition = get_edition_info()
    now_ts = int(time.time())
    prev_data["top"] = build_merged_top_cards(
        [],
        prev_data.get("top", []),
        clean_important,
        date_str,
        now_ts,
        limit=3,
    )

    news_counts = {}
    noise_counts = {}
    for card in clean_important:
        news_counts[card["ticker"]] = news_counts.get(card["ticker"], 0) + 1
    for card in clean_noise:
        noise_counts[card["ticker"]] = noise_counts.get(card["ticker"], 0) + 1

    portfolio = build_portfolio_snapshot(
        quotes,
        news_counts,
        noise_counts,
        prev_portfolio=prev_portfolio,
        earnings_by_ticker=earnings_map,
        market_caps=market_caps,
    )

    prev_data.setdefault("date", date_str)
    prev_data.setdefault("time", time_str)
    prev_data.setdefault("edition", edition)
    prev_data["tz"] = get_tz_label(now)
    prev_data["updated_ts"] = now_ts
    prev_data["earnings_updated_date"] = earnings_updated_date
    prev_data["market_context"] = market_context
    prev_data["portfolio"] = portfolio

    # Заодно синхронизируем и очищаем от дублей недельный архив
    if clean_important:
        update_weekly_archive(clean_important)

    env = load_env()
    weekly = build_weekly_digest(prev_data, env, now=now)
    blocks = format_weekly_telegram_blocks(weekly)

    if send_telegram_flag:
        token = env.get("BOT_TOKEN", "")
        raw_chat_ids = env.get("CHAT_ID", "")
        chat_ids = [cid.strip() for cid in raw_chat_ids.split(",") if cid.strip()]
        if not token or not chat_ids:
            print("Проверь настройки: должны быть заполнены и BOT_TOKEN, и CHAT_ID.")
            return
        webapp_url = env.get("WEBAPP_URL", DEFAULT_WEBAPP_URL).strip() or None
        delivered = send_telegram_many(token, chat_ids, blocks, webapp_url=webapp_url)
        if delivered > 0:
            weekly["sent"] = True
            print(f"Готово! Недельная сводка ({weekly['period_label']}) отправлена ({delivered}/{len(chat_ids)}).")
        else:
            print("Внимание: не удалось доставить недельную сводку ни одному получателю.")
    else:
        print("\n--- ПРЕДПРОСМОТР НЕДЕЛЬНОЙ СВОДКИ (в Telegram не отправлено) ---")
        print("\n\n".join(blocks))
        print("--- КОНЕЦ ПРЕДПРОСМОТРА ---\n")

    prev_data["weekly"] = weekly
    os.makedirs(os.path.dirname(WEBAPP_DATA_FILE), exist_ok=True)
    with open(WEBAPP_DATA_FILE, "w", encoding="utf-8") as file:
        json.dump(prev_data, file, ensure_ascii=False, indent=2)
    print(f"Недельная сводка сохранена в {WEBAPP_DATA_FILE}.")


def refresh_quotes_only(force_earnings=False):
    """Быстро обновляем котировки, 3-месячные графики, календарь отчётов и досье в docs/data.json (0 запросов к ИИ)."""
    if not os.path.exists(WEBAPP_DATA_FILE):
        print("Файл docs/data.json пока не создан — запусти сначала python3 news_bot.py --test")
        return
    with open(WEBAPP_DATA_FILE, encoding="utf-8") as file:
        data = json.load(file)

    quotes = fetch_all_quotes()
    earnings_map, earnings_updated_date = resolve_earnings(data, force=force_earnings)
    market_context = fetch_market_context(prev_context=data.get("market_context"))
    market_caps = {}
    try:
        market_caps = fetch_tradingview_market_caps(COMPANIES)
    except Exception as err:
        print(f"  Капитализация TradingView временно недоступна ({err})")

    # Попутно проводим аудит текущих карточек (страховка «Важное vs Фон», чистка дублей и source)
    clean_important, clean_noise = sanitize_feed_cards(
        data.get("important", []),
        data.get("noise", []),
    )
    data["important"] = clean_important
    data["noise"] = clean_noise

    date_str, time_str, edition = get_edition_info()
    now_ts = int(time.time())
    data["top"] = build_merged_top_cards(
        [],
        data.get("top", []),
        clean_important,
        date_str,
        now_ts,
        limit=3,
    )

    news_counts = {}
    noise_counts = {}
    for card in clean_important:
        news_counts[card["ticker"]] = news_counts.get(card["ticker"], 0) + 1
    for card in clean_noise:
        noise_counts[card["ticker"]] = noise_counts.get(card["ticker"], 0) + 1

    portfolio = build_portfolio_snapshot(
        quotes,
        news_counts,
        noise_counts,
        prev_portfolio=data.get("portfolio", []),
        earnings_by_ticker=earnings_map,
        market_caps=market_caps,
    )

    data["date"] = date_str
    data["time"] = time_str
    data["edition"] = edition
    data["tz"] = get_tz_label()
    data["updated_ts"] = now_ts
    data["earnings_updated_date"] = earnings_updated_date
    data["market_context"] = market_context
    data["portfolio"] = portfolio

    if data.get("important"):
        update_weekly_archive(data["important"])

    with open(WEBAPP_DATA_FILE, "w", encoding="utf-8") as file:
        json.dump(data, file, ensure_ascii=False, indent=2)
    print(f"Готово! Обновил 3-месячные графики, даты отчётов и досье для 14 компаний в {WEBAPP_DATA_FILE}.")


def load_recent_sent_by_ticker(days=3, per_ticker=8):
    """
    Собираем короткий список тем, которые бот уже присылал за последние 3 дня по каждой компании,
    чтобы ИИ не пропускал в ленту пересказы одной и той же истории из других СМИ.
    """
    cutoff_ts = int(time.time()) - days * 86400
    pool = []
    if os.path.exists(WEEKLY_ARCHIVE_FILE):
        try:
            with open(WEEKLY_ARCHIVE_FILE, encoding="utf-8") as file:
                loaded = json.load(file)
                if isinstance(loaded, list):
                    pool.extend(loaded)
        except Exception:
            pass
    if os.path.exists(WEBAPP_DATA_FILE):
        try:
            with open(WEBAPP_DATA_FILE, encoding="utf-8") as file:
                data = json.load(file)
            pool.extend(data.get("important") or [])
            pool.extend(data.get("noise") or [])
        except Exception:
            pass

    pool.sort(key=lambda c: int(c.get("published_ts") or 0), reverse=True)
    by_ticker = {}
    seen_sigs = set()
    for card in pool:
        if not isinstance(card, dict):
            continue
        ts = int(card.get("published_ts") or 0)
        if ts < cutoff_ts:
            continue
        ticker = card.get("ticker")
        if not ticker:
            continue
        text = (card.get("short_line") or card.get("summary", "").split(".")[0]).strip().rstrip(".")
        if not text:
            continue
        sig = f"{ticker}:{re.sub(r'[^a-zа-яё0-9]+', ' ', text.lower()).strip()}"
        if sig in seen_sigs:
            continue
        seen_sigs.add(sig)
        bucket = by_ticker.setdefault(ticker, [])
        if len(bucket) >= per_ticker:
            continue
        day_str = _format_date_ru_short(datetime.fromtimestamp(ts, tz=TIMEZONE).date())
        bucket.append(f"{text[:95]} ({day_str})")
    return by_ticker


def main():
    if "--refresh-quotes" in sys.argv:
        refresh_quotes_only(force_earnings="--force" in sys.argv)
        return

    if "--weekly-preview" in sys.argv:
        run_weekly_digest(send_telegram_flag=False, scheduled_mode=False, force_mode=True)
        return

    if "--weekly" in sys.argv:
        run_weekly_digest(send_telegram_flag=True, scheduled_mode=False, force_mode="--force" in sys.argv)
        return

    test_mode = "--test" in sys.argv
    force_mode = "--force" in sys.argv
    scheduled_mode = "--scheduled" in sys.argv

    if scheduled_mode and not force_mode:
        now = datetime.now(TIMEZONE)
        if is_weekly_scheduled_slot(now):
            run_weekly_digest(send_telegram_flag=True, scheduled_mode=True, force_mode=False)
            return
        if not is_scheduled_slot(now):
            print(
                f"Сейчас в Стокгольме {now.strftime('%H:%M')} {get_tz_label(now)} — "
                "это не целевой слот расписания (сезонный сдвиг), пропускаю запуск."
            )
            return

    if not test_mode and not force_mode and is_quiet_hours():
        now_str = datetime.now(TIMEZONE).strftime("%H:%M")
        print(f"Сейчас в Стокгольме {now_str} — тихий ночной режим, бот отдыхает.")
        return

    env = load_env()
    token = env.get("BOT_TOKEN", "")
    raw_chat_ids = env.get("CHAT_ID", "")
    chat_ids = [cid.strip() for cid in raw_chat_ids.split(",") if cid.strip()]

    if not token or not chat_ids:
        print("Проверь настройки: должны быть заполнены и BOT_TOKEN, и CHAT_ID.")
        return

    seen = {} if test_mode else load_seen()
    recent_sent_by_ticker = {} if test_mode else load_recent_sent_by_ticker(days=3, per_ticker=8)
    seen_norm = {
        normalize_news_id(k.split(":", 1)[0], k.split(":", 1)[1])
        for k in seen
        if ":" in k
    }
    candidates_by_id = {}
    ai_input = []
    company_order = []

    print("Ищу важные новости и официальные документы по 14 компаниям...")
    for index, company in enumerate(COMPANIES):
        if index > 0:
            time.sleep(0.5)  # Маленькая пауза, чтобы Google News не ограничивал запросы

        # 1) Официальные первоисточники (SEC EDGAR, MFN Nasdaq Stockholm, CATL Official)
        official_items = fetch_official_news(company)

        # 2) Прямые ссылки через Yahoo Finance RSS (без редиректа Google News)
        yahoo_items = fetch_yahoo_rss(company)

        # 3) Google News RSS (добавляет шведскую прессу и профильные авиа/космо-издания)
        rss_items = []
        try:
            rss_items = fetch_news(company)
        except Exception as error:
            print(f"  {company['ticker']}: не удалось загрузить Google News ({error})")

        if not official_items and not yahoo_items and not rss_items:
            continue

        # Приоритет:
        # 1) официальные документы (SEC / MFN / CATL)
        # 2) прямые деловые новости из Yahoo RSS (без блогов Trefis/Motley Fool, чтобы не забить слоты)
        # 3) Google News RSS (с подменой редиректа на прямую ссылку Yahoo, если заголовок совпал!)
        # 4) блоговые статьи Yahoo — только если остались свободные слоты
        yahoo_by_norm = {}
        yahoo_primary = []
        yahoo_secondary = []
        for y_item in yahoo_items:
            yk = normalize_news_id(company["ticker"], y_item["title"], y_item.get("source", ""))
            yahoo_by_norm.setdefault(yk, y_item)
            if is_low_signal_url(y_item["link"]):
                yahoo_secondary.append(y_item)
            else:
                yahoo_primary.append(y_item)

        # Обновляем Google News прямыми ссылками там, где статья есть в Yahoo RSS
        for g_item in rss_items:
            gk = normalize_news_id(company["ticker"], g_item["title"], g_item.get("source", ""))
            matched_y = yahoo_by_norm.get(gk)
            if matched_y:
                g_item["link"] = matched_y["link"]
                g_item["is_direct"] = True
                if len(matched_y.get("snippet", "")) > len(g_item.get("snippet", "")):
                    g_item["snippet"] = matched_y["snippet"]

        # Оставляем место и для Yahoo (до 3 деловых), и для Google News (Reuters / DI / профильные СМИ)
        items = official_items + yahoo_primary[:3] + rss_items + yahoo_primary[3:] + yahoo_secondary
        max_cands = CANDIDATES_PER_COMPANY + (1 if official_items else 0)

        fresh_candidates = []
        batch_norm_keys = set()
        for item in items:
            raw_news_id = f"{company['ticker']}:{item['title'].lower()}"
            news_id = item.get("custom_id") or normalize_news_id(
                company["ticker"], item["title"], item.get("source", "")
            )
            if raw_news_id in seen or news_id in seen or news_id in seen_norm or news_id in batch_norm_keys:
                continue
            batch_norm_keys.add(news_id)
            cand_id = len(candidates_by_id)
            candidates_by_id[cand_id] = {
                "company": company,
                "item": item,
                "news_id": news_id,
            }
            cand_payload = {
                "id": cand_id,
                "title": item["title"],
                "source": item["source"],
                "snippet": item["snippet"],
            }
            if item.get("is_official"):
                cand_payload["is_official"] = True
            if item.get("event_hint"):
                cand_payload["event_hint"] = item["event_hint"]
            fresh_candidates.append(cand_payload)
            if len(fresh_candidates) >= max_cands:
                break

        if fresh_candidates:
            company_order.append(company)
            company_payload = {
                "ticker": company["ticker"],
                "company": company["name"],
                "candidates": fresh_candidates,
            }
            recent_topics = recent_sent_by_ticker.get(company["ticker"])
            if recent_topics:
                company_payload["already_sent"] = recent_topics
            ai_input.append(company_payload)
        off_count = sum(1 for c in fresh_candidates if c.get("is_official"))
        off_note = f" (официальных: {off_count})" if off_count else ""
        print(f"  {company['ticker']}: отобрано кандидатов — {len(fresh_candidates)}{off_note}")

    if not ai_input:
        print("Новых значимых новостей пока нет — в Telegram ничего не отправляю.")
        if not test_mode and os.path.exists(WEBAPP_DATA_FILE):
            print("Тихо обновляю котировки для Mini App...")
            refresh_quotes_only()
        return

    ai_choices = {}
    used_model = None
    try:
        ai_choices, used_model = summarize_news(ai_input, env)
        print(f"ИИ отобрал главные новости и сделал выжимку через: {used_model}")
    except Exception as error:
        print(f"ИИ сейчас недоступен ({error}). Отправлю по 1 свежему заголовку.")

    # Делим новости на важные (по группам) и рыночный шум (в самый низ)
    important_by_group = {}
    important_flat = []
    noise_entries = []
    picked_ids = set()
    sent_count = 0

    for block in ai_input:
        ticker = block["ticker"]
        if used_model is not None:
            # Все просмотренные ИИ кандидаты запоминаем в seen, чтобы не гонять
            # отброшенные дубли/шум в Gemini по кругу каждые 3 часа
            for cand in block["candidates"]:
                cand_obj = candidates_by_id.get(cand["id"])
                if cand_obj:
                    seen[cand_obj["news_id"]] = None

            choices = ai_choices.get(ticker, [])
            for choice in choices:
                pick_id = choice.get("pick_id")
                if pick_id not in candidates_by_id or pick_id in picked_ids:
                    continue
                picked_ids.add(pick_id)
                picked = candidates_by_id[pick_id]
                seen[picked["news_id"]] = None
                sent_count += 1
                is_noise = bool(choice.get("is_noise"))
                if is_noise:
                    item_meta = picked["item"]
                    promote, suggested_tone = should_promote_to_important(
                        title=item_meta.get("title", ""),
                        snippet=item_meta.get("snippet", ""),
                        short_line=choice.get("short_line", ""),
                        summary=choice.get("summary", ""),
                        source=item_meta.get("source", ""),
                        link=item_meta.get("link", ""),
                        is_official=bool(item_meta.get("is_official")),
                    )
                    if promote:
                        is_noise = False
                        choice = dict(choice)
                        choice["is_noise"] = False
                        if suggested_tone and (choice.get("tone") or "Нейтрально") == "Нейтрально":
                            choice["tone"] = suggested_tone
                if is_noise:
                    noise_entries.append((picked, choice))
                else:
                    group = picked["company"]["group"]
                    important_by_group.setdefault(group, []).append((picked, choice))
                    important_flat.append((picked, choice))
        else:
            picked = candidates_by_id[block["candidates"][0]["id"]]
            seen[picked["news_id"]] = None
            group = picked["company"]["group"]
            important_by_group.setdefault(group, []).append((picked, None))
            important_flat.append((picked, None))
            sent_count += 1

    if sent_count == 0:
        print("Новых новостей для отправки нет — в Telegram ничего не отправляю.")
        if not test_mode:
            if used_model is not None:
                save_seen(seen)
            if os.path.exists(WEBAPP_DATA_FILE):
                print("Тихо обновляю котировки для Mini App...")
                refresh_quotes_only()
        return

    date_str, time_str, edition = get_edition_info()
    quotes = fetch_all_quotes()

    # Выбираем до 3 самых важных событий дня для блока «Ключевое сегодня» —
    # стараемся брать из разных секторов, чтобы не было 3 новостей из одной отрасли
    top_candidates = [pair for pair in important_flat if pair[1] and pair[1].get("is_top")]
    if not top_candidates:
        top_candidates = list(important_flat)

    top_items = []
    used_groups = set()
    used_ids = set()
    for pair in top_candidates:
        grp = pair[0]["company"]["group"]
        nid = pair[0]["news_id"]
        if grp not in used_groups:
            top_items.append(pair)
            used_groups.add(grp)
            used_ids.add(nid)
            if len(top_items) == 3:
                break
    if len(top_items) < 3:
        for pair in top_candidates:
            nid = pair[0]["news_id"]
            if nid not in used_ids:
                top_items.append(pair)
                used_ids.add(nid)
                if len(top_items) == 3:
                    break

    # Сохраняем полный выпуск + котировки + портфель для Telegram Mini App
    total_important, _total_noise, market_context = save_webapp_data(
        date_str,
        time_str,
        edition,
        important_flat,
        noise_entries,
        quotes,
        merge_history=not test_mode,
    )

    # Если важных событий нет (только фоновые блоги), тихо обновляем Mini App и память, не беспокоя пушем
    if not important_flat and not test_mode and not force_mode:
        save_seen(seen)
        print(
            f"Важных событий нет (только рыночный фон: {len(noise_entries)}) — "
            f"обновил Mini App и память ({SEEN_FILE}), в Telegram не беспокою."
        )
        return

    # Считаем баланс тональности строго по важным событиям выпуска (без шума — как в Mini App)
    pos_c = neu_c = risk_c = 0
    for _, ai_data in important_flat:
        dot = format_tone_dot(ai_data["tone"] if ai_data else "")
        if dot == "🟢":
            pos_c += 1
        elif dot == "🔴":
            risk_c += 1
        else:
            neu_c += 1

    # Лаконичное, дорогое сообщение в чате Telegram + кнопка открытия Mini App
    blocks = [
        f"<b>VECTORNEWS · {date_str.upper()}</b>\n"
        f"<i>{edition} · {time_str} (Стокгольм)</i>"
    ]

    if top_items:
        top_lines = ["<b>Ключевое сегодня</b>"]
        for picked, ai_data in top_items:
            company = picked["company"]
            dot = format_tone_dot(ai_data["tone"] if ai_data else "")
            short = (
                (ai_data.get("short_line") or ai_data.get("summary", "").split(".")[0])
                if ai_data
                else picked["item"]["title"]
            )
            off_mark = "🏛 " if picked["item"].get("is_official") else ""
            ev_type = ai_data.get("event_type", "news") if ai_data else "news"
            ev_mark = "📊 " if ev_type == "earnings" else ("🎙 " if ev_type == "speech" else "")
            top_lines.append(
                f"{dot} {off_mark}{ev_mark}<code>{company['ticker']}</code> — {html.escape(short)}"
            )
        blocks.append("<blockquote>" + "\n".join(top_lines) + "</blockquote>")

    if important_flat:
        summary_lines = [
            f"Новых событий в выпуске: <b>{len(important_flat)}</b>"
            + (f" · фон: {len(noise_entries)}" if noise_entries else ""),
            f"🟢 {pos_c}  ·  ⚪ {neu_c}  ·  🔴 {risk_c}",
        ]
    else:
        summary_lines = [
            f"Важных событий нет · рыночный фон: <b>{len(noise_entries)}</b>"
        ]
    if total_important > len(important_flat):
        summary_lines.append(f"Всего в ленте Mini App: {total_important}")
    vol_surge_line = format_volume_surge_line_telegram(quotes)
    if vol_surge_line:
        summary_lines.append(vol_surge_line)
    mkt_line = format_market_line_telegram(market_context, pct_key="change_pct", prefix="Рынок")
    if mkt_line:
        summary_lines.append(f"<i>{html.escape(mkt_line)}</i>")
    blocks.append("\n".join(summary_lines))

    webapp_url = env.get("WEBAPP_URL", DEFAULT_WEBAPP_URL).strip() or None
    delivered = send_telegram_many(token, chat_ids, blocks, webapp_url=webapp_url)
    if delivered == 0:
        raise RuntimeError("Не удалось отправить сводку ни одному получателю Telegram.")

    if not test_mode:
        save_seen(seen)
        print(
            f"Готово! Отправлено ({delivered}/{len(chat_ids)}), событий: {len(important_flat)}. "
            f"Память обновлена ({SEEN_FILE})."
        )
    else:
        print(
            f"Тестовая сводка отправлена ({delivered}/{len(chat_ids)}, событий: {len(important_flat)}). "
            f"Память {SEEN_FILE} не менял."
        )


if __name__ == "__main__":
    main()
