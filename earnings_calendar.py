from datetime import date, datetime, timezone
import html
import json
import re
import time
import urllib.request
from zoneinfo import ZoneInfo

TIMEZONE = ZoneInfo("Europe/Stockholm")
USER_AGENT = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/120.0 Safari/537.36"

# Исключаем не-отчётные события в календарях MFN (годовые собрания акционеров и т.п.)
MFN_REPORT_KEYWORDS = (
    "bokslutskommunik",
    "kvartalsrapport",
    "delårsrapport",
    "årsredovisning",
    "year-end report",
    "interim report",
    "quarterly report",
    "q1",
    "q2",
    "q3",
    "q4",
)
MFN_SKIP_KEYWORDS = ("årsstämma", "bolagsstämma", "annual general meeting", "agm", "extraordinary")


def _today_stockholm():
    return datetime.now(TIMEZONE).date()


def _http_request(url, data=None, headers=None, timeout=15):
    req_headers = {"User-Agent": USER_AGENT}
    if headers:
        req_headers.update(headers)
    method = "POST" if data is not None else "GET"
    for attempt in range(2):
        try:
            req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read().decode("utf-8", errors="ignore")
        except Exception:
            if attempt == 0:
                time.sleep(1.5)
                continue
            raise


def _translate_mfn_label(raw_label):
    """Переводим название шведского отчёта из MFN.se в понятную короткую метку на русском."""
    clean = re.sub(r"\s+", " ", html.unescape(raw_label or "")).strip()
    low = clean.lower()
    year_m = re.search(r"20\d{2}", clean)
    year = year_m.group(0) if year_m else ""
    q_m = re.search(r"\bQ([1-4])\b", clean, flags=re.I)

    if "bokslutskommunik" in low or "year-end" in low:
        return f"Годовой отчёт {year}".strip()
    if "årsredovisning" in low or "annual report" in low:
        return f"Годовой отчёт {year}".strip()
    if q_m:
        return f"Отчёт Q{q_m.group(1)} {year}".strip()
    if "kvartalsrapport" in low or "delårsrapport" in low or "interim" in low:
        return f"Квартальный отчёт {year}".strip()
    return clean[:48]


def fetch_mfn_calendar(company, today=None):
    """
    Парсим официальный финансовый календарь Nasdaq Stockholm (MFN.se) для шведских компаний.
    Возвращает ближайший будущий отчёт (>= today) или None.
    """
    page_url = company.get("mfn_page")
    if not page_url:
        return None

    ref_today = today or _today_stockholm()
    body = _http_request(page_url, timeout=15)

    table_m = re.search(
        r'<table[^>]*class="[^"]*table-calender[^"]*"[^>]*>(.*?)</table>',
        body,
        flags=re.S | re.I,
    )
    if not table_m:
        return None

    candidates = []
    for row_html in re.findall(r"<tr[^>]*>(.*?)</tr>", table_m.group(1), flags=re.S | re.I):
        cells = [
            re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", c))).strip()
            for c in re.findall(r"<td[^>]*>(.*?)</td>", row_html, flags=re.S | re.I)
        ]
        if len(cells) < 3:
            continue
        date_str, time_str, label = cells[0], cells[1], cells[2]
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_str):
            continue
        try:
            ev_date = date.fromisoformat(date_str)
        except ValueError:
            continue
        if ev_date < ref_today:
            continue

        low_label = label.lower()
        if any(skip in low_label for skip in MFN_SKIP_KEYWORDS):
            continue
        if not any(kw in low_label for kw in MFN_REPORT_KEYWORDS):
            continue

        clean_time = time_str if re.fullmatch(r"\d{2}:\d{2}", time_str) else ""
        candidates.append(
            {
                "date": date_str,
                "confirmed": True,
                "session": clean_time or "до открытия",
                "period": _translate_mfn_label(label),
                "source": "MFN · Nasdaq Stockholm",
            }
        )

    if not candidates:
        return None
    candidates.sort(key=lambda item: item["date"])
    return candidates[0]


MONTHS_SHORT_RU = {
    1: "янв",
    2: "фев",
    3: "мар",
    4: "апр",
    5: "май",
    6: "июн",
    7: "июл",
    8: "авг",
    9: "сен",
    10: "окт",
    11: "ноя",
    12: "дек",
}


def _period_from_fq_end(fq_end_ts):
    """Форматируем конец отчётного периода без гадания по фискальному году (например, у Oracle FY с июня)."""
    if not isinstance(fq_end_ts, (int, float)) or fq_end_ts <= 0:
        return ""
    try:
        d = datetime.fromtimestamp(int(fq_end_ts), tz=timezone.utc).date()
        return f"период до {MONTHS_SHORT_RU[d.month]} {d.year}"
    except Exception:
        return ""


def fetch_tradingview_earnings(companies, today=None):
    """
    Одним быстрым JSON-запросом забираем даты ближайших отчётов для всех бумаг портфеля.
    Строго отличаем назначенную сессию (до открытия / после закрытия) от ориентировочного расчёта (time == 0).
    """
    ref_today = today or _today_stockholm()
    symbol_to_ticker = {}
    symbols = []
    for comp in companies:
        tv_sym = comp.get("tv_symbol")
        if tv_sym:
            symbol_to_ticker[tv_sym] = comp["ticker"]
            symbols.append(tv_sym)

    if not symbols:
        return {}

    payload = json.dumps(
        {
            "symbols": {"tickers": symbols, "query": {"types": []}},
            "columns": [
                "name",
                "earnings_release_next_date",
                "earnings_release_next_trading_date_fq",
                "earnings_release_next_time",
                "earnings_release_next_calendar_date",
            ],
        }
    ).encode("utf-8")

    raw = _http_request(
        "https://scanner.tradingview.com/global/scan",
        data=payload,
        headers={"Content-Type": "application/json"},
        timeout=15,
    )
    data = json.loads(raw)

    results = {}
    for row in data.get("data") or []:
        tv_sym = row.get("s")
        ticker = symbol_to_ticker.get(tv_sym)
        if not ticker:
            continue
        vals = row.get("d") or []
        if len(vals) < 5:
            continue

        next_ts = vals[1]
        trd_ts = vals[2]
        time_code = vals[3]
        fq_end_ts = vals[4]

        # Берём торговую дату релиза (trd_ts точнее в календарном дне UTC), иначе next_ts
        chosen_ts = trd_ts if isinstance(trd_ts, (int, float)) and trd_ts > 0 else next_ts
        if not isinstance(chosen_ts, (int, float)) or chosen_ts <= 0:
            continue

        ev_date = datetime.fromtimestamp(int(chosen_ts), tz=timezone.utc).date()
        # Отсекаем устаревшие даты и аномально далёкие (> 400 дней)
        delta_days = (ev_date - ref_today).days
        if delta_days < 0 or delta_days > 400:
            continue

        if time_code == -1:
            confirmed = True
            session = "до открытия"
        elif time_code == 1:
            confirmed = True
            session = "после закрытия"
        else:
            confirmed = False
            session = ""

        results[ticker] = {
            "date": ev_date.isoformat(),
            "confirmed": confirmed,
            "session": session,
            "period": _period_from_fq_end(fq_end_ts),
            "source": "Календарь биржи",
        }

    return results


def fetch_all_earnings(companies, prev_by_ticker=None, today=None):
    """
    Собираем верифицированные даты ближайших отчётов по всем 14 компаниям (0 запросов к ИИ):
    1) Для шведских бумаг (ACTI, XBRANE) приоритет у официального календаря MFN.se (Nasdaq Stockholm).
    2) Для американских бумаг и CATL (и запасным для Швеции) — единый запрос TradingView Scanner.
    3) Если источник временно недоступен, сохраняем прошлую валидную будущую дату (>= today),
       устаревшие даты автоматически сбрасываются.
    """
    ref_today = today or _today_stockholm()
    prev_map = prev_by_ticker or {}

    print("Обновляю календарь ближайших отчётов (Earnings)...")
    tv_map = {}
    try:
        tv_map = fetch_tradingview_earnings(companies, today=ref_today)
    except Exception as err:
        print(f"  Календарь TradingView временно недоступен ({err})")

    earnings = {}
    for comp in companies:
        ticker = comp["ticker"]
        entry = None

        if comp.get("mfn_page"):
            try:
                entry = fetch_mfn_calendar(comp, today=ref_today)
            except Exception as err:
                print(f"  [{ticker}] MFN календарь временно недоступен ({err})")

        if not entry:
            entry = tv_map.get(ticker)

        if not entry:
            prev_entry = prev_map.get(ticker)
            if isinstance(prev_entry, dict) and prev_entry.get("date"):
                try:
                    if date.fromisoformat(prev_entry["date"]) >= ref_today:
                        entry = prev_entry
                except ValueError:
                    entry = None

        earnings[ticker] = entry
        if entry:
            mark = "подтверждён" if entry.get("confirmed") else "ориент."
            extra = f" · {entry['session']}" if entry.get("session") else ""
            print(f"  {ticker:7}: {entry['date']} ({mark}{extra})")
        else:
            print(f"  {ticker:7}: дата пока не объявлена")

    return earnings


def needs_earnings_refresh(prev_data, companies, today=None):
    """Обновляем календарь отчётов 1 раз в день (или если есть пропуски / прошедшая дата)."""
    ref_today = today or _today_stockholm()
    if not isinstance(prev_data, dict):
        return True
    if prev_data.get("earnings_updated_date") != ref_today.isoformat():
        return True

    prev_portfolio = prev_data.get("portfolio") or []
    if len(prev_portfolio) < len(companies):
        return True

    has_any = False
    for item in prev_portfolio:
        ev = item.get("earnings")
        if isinstance(ev, dict) and ev.get("date"):
            has_any = True
            try:
                if date.fromisoformat(ev["date"]) < ref_today:
                    return True
            except ValueError:
                return True
    return not has_any


def fetch_tradingview_market_caps(companies):
    """
    Одним быстрым JSON-запросом забираем публичную рыночную капитализацию (в USD)
    для всех 14 компаний портфеля (0 запросов к ИИ, без API-ключей).
    """
    symbol_to_ticker = {}
    symbols = []
    for comp in companies:
        tv_sym = comp.get("tv_symbol")
        if tv_sym:
            symbol_to_ticker[tv_sym] = comp["ticker"]
            symbols.append(tv_sym)

    if not symbols:
        return {}

    payload = json.dumps(
        {
            "symbols": {"tickers": symbols, "query": {"types": []}},
            "columns": ["name", "market_cap_basic"],
        }
    ).encode("utf-8")

    raw = _http_request(
        "https://scanner.tradingview.com/global/scan",
        data=payload,
        headers={"Content-Type": "application/json"},
        timeout=15,
    )
    data = json.loads(raw)

    caps = {}
    for row in data.get("data") or []:
        tv_sym = row.get("s")
        ticker = symbol_to_ticker.get(tv_sym)
        if not ticker:
            continue
        vals = row.get("d") or []
        if len(vals) < 2:
            continue
        mcap = vals[1]
        if isinstance(mcap, (int, float)) and mcap > 0:
            caps[ticker] = round(float(mcap))
    return caps

