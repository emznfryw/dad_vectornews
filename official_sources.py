from datetime import datetime, timezone
import email.utils
import html
from html.parser import HTMLParser
import json
import re
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

SEC_USER_AGENT = "VectorNewsResearch nikolay.vectornews@gmail.com"
BROWSER_USER_AGENT = "Mozilla/5.0"

# Важные официальные формы SEC:
# - существенные события и отчётность (8-K, 6-K, 10-Q, 10-K, 20-F)
# - риск размытия / допэмиссия / перепродажа акций (S-3, F-3, 424B5, 424B7)
# - вход/выход крупных акционеров >5% и фондов-активистов (SCHEDULE 13D/13G, SC 13D/13G)
SEC_IMPORTANT_FORMS = {
    "8-K",
    "8-K/A",
    "6-K",
    "10-Q",
    "10-K",
    "20-F",
    "S-3",
    "S-3ASR",
    "S-3/A",
    "F-3",
    "F-3ASR",
    "424B5",
    "424B7",
    "SCHEDULE 13D",
    "SCHEDULE 13D/A",
    "SC 13D",
    "SC 13D/A",
    "SCHEDULE 13G",
    "SCHEDULE 13G/A",
    "SC 13G",
    "SC 13G/A",
}

SEC_DILUTION_FORMS = {"S-3", "S-3ASR", "S-3/A", "F-3", "F-3ASR", "424B5", "424B7"}
SEC_WHALE_FORMS = {
    "SCHEDULE 13D",
    "SCHEDULE 13D/A",
    "SC 13D",
    "SC 13D/A",
    "SCHEDULE 13G",
    "SCHEDULE 13G/A",
    "SC 13G",
    "SC 13G/A",
}

SEC_FORM_LABELS = {
    "S-3": "регистрация выпуска акций (риск размытия)",
    "S-3ASR": "автоматическая регистрация выпуска акций (риск размытия)",
    "S-3/A": "поправка к регистрации выпуска акций",
    "F-3": "регистрация выпуска акций (риск размытия)",
    "F-3ASR": "регистрация выпуска акций (риск размытия)",
    "424B5": "размещение / продажа акций (ATM / допэмиссия)",
    "424B7": "проспект перепродажи акций акционерами",
    "SCHEDULE 13D": "крупная доля >5% (активист / стратег)",
    "SCHEDULE 13D/A": "изменение крупной доли >5% (активист / стратег)",
    "SC 13D": "крупная доля >5% (активист / стратег)",
    "SC 13D/A": "изменение крупной доли >5% (активист / стратег)",
    "SCHEDULE 13G": "крупная доля >5% (институциональный фонд)",
    "SCHEDULE 13G/A": "изменение крупной доли >5% (фонд)",
    "SC 13G": "крупная доля >5% (институциональный фонд)",
    "SC 13G/A": "изменение крупной доли >5% (фонд)",
}

SEC_ITEM_LABELS = {
    "1.01": "существенное соглашение",
    "1.02": "расторжение соглашения",
    "1.05": "инцидент кибербезопасности",
    "2.01": "сделка M&A / активы",
    "2.02": "финансовые результаты",
    "2.03": "долговые обязательства",
    "2.05": "реструктуризация / сокращения",
    "3.01": "уведомление о делистинге",
    "3.02": "выпуск акций",
    "4.01": "смена аудитора",
    "4.02": "пересмотр отчётности",
    "5.02": "изменения в руководстве",
    "5.07": "итоги голосования акционеров",
    "7.01": "раскрытие Reg FD",
    "8.01": "важное событие",
}

MAX_DOC_BYTES = 262144  # Читаем максимум 256 КБ HTML, чтобы не качать многомегабайтные 10-K целиком
MAX_TEXT_CHARS = 1600
MAX_REPORT_CHARS = 4200  # Для квартальных отчётов и выступлений берём больше текста ради всех ключевых цифр

EARNINGS_RE = re.compile(
    r"(delårsrapport|bokslutskommunik|årsredovisning|interim report|quarterly report|"
    r"year-end report|full-year|financial results|earnings release|q[1-4]\s*20\d\d\s+results)",
    flags=re.I,
)
SPEECH_RE = re.compile(
    r"(summit|keynote|conference|investor day|capital markets day|fireside chat|"
    r"earnings call|webcast|ceo\s+highlights|chairman|forum)",
    flags=re.I,
)


def _strip_html(raw_html):
    """Удаляем скрипты, стили, скрытые метаданные SEC iXBRL и HTML-теги."""
    cleaned = re.sub(
        r"<(script|style|noscript|svg|ix:header)\b[^>]*>.*?</\1>",
        " ",
        raw_html or "",
        flags=re.S | re.I,
    )
    cleaned = re.sub(r"<[^>]+>", " ", cleaned)
    return re.sub(r"\s+", " ", html.unescape(cleaned)).strip()


class _ClassBlockTextExtractor(HTMLParser):
    """Надёжно достаёт текст из нужного HTML-блока (например, .mfn-body), учитывая вложенные <div>."""

    def __init__(self, target_class):
        super().__init__()
        self.target_class = target_class
        self.capture_depth = 0
        self.skip_depth = 0
        self.chunks = []

    def handle_starttag(self, tag, attrs):
        tag_l = tag.lower()
        if tag_l in ("script", "style", "noscript"):
            self.skip_depth += 1
            return
        if self.capture_depth > 0:
            self.capture_depth += 1
            if tag_l in ("p", "br", "li", "h1", "h2", "h3", "div"):
                self.chunks.append(" ")
            return
        attr_map = dict(attrs)
        cls = attr_map.get("class") or ""
        if self.target_class in cls.split():
            self.capture_depth = 1

    def handle_endtag(self, tag):
        tag_l = tag.lower()
        if tag_l in ("script", "style", "noscript"):
            if self.skip_depth > 0:
                self.skip_depth -= 1
            return
        if self.capture_depth > 0:
            self.capture_depth -= 1

    def handle_data(self, data):
        if self.capture_depth > 0 and self.skip_depth == 0:
            self.chunks.append(data)

    def get_text(self):
        return re.sub(r"\s+", " ", html.unescape("".join(self.chunks))).strip()


def _http_get_text(url, headers=None, timeout=20, max_bytes=MAX_DOC_BYTES):
    req_headers = {"User-Agent": BROWSER_USER_AGENT}
    if headers:
        req_headers.update(headers)
    for attempt in range(2):
        try:
            request = urllib.request.Request(url, headers=req_headers)
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = response.read(max_bytes) if max_bytes else response.read()
            return raw.decode("utf-8", errors="ignore")
        except Exception:
            if attempt == 0:
                time.sleep(1.5)
                continue
            raise


def _parse_sec_timestamp(acceptance_dt, filing_date):
    """Парсим дату/время публикации документа в SEC EDGAR в Unix timestamp."""
    if acceptance_dt:
        try:
            iso = acceptance_dt.replace("Z", "+00:00")
            return datetime.fromisoformat(iso).timestamp()
        except Exception:
            pass
    if filing_date:
        try:
            dt = datetime.strptime(filing_date, "%Y-%m-%d").replace(
                hour=16, minute=0, tzinfo=timezone.utc
            )
            return dt.timestamp()
        except Exception:
            pass
    return 0.0


def _extract_sec_body(raw_html, form="", max_chars=MAX_TEXT_CHARS):
    """Достаём суть документа SEC, пропуская стандартную титульную шапку формы."""
    text = _strip_html(raw_html)
    if not text:
        return ""
    form_u = (form or "").upper()

    if form_u in SEC_WHALE_FORMS:
        # Сохраняем имя эмитента (чьи именно акции!), чтобы не путать случаи, когда сама компания
        # (например, Boeing или Unusual Machines) выступает покупателем доли в другой компании
        issuer_prefix = ""
        m_issuer = re.search(
            r"Act\s+of\s+1934\s+(?:\([^)]{0,60}\)\s*)?(.{2,110}?)\s*\(Name\s+of\s+Issuer\)",
            text[:1400],
            flags=re.I,
        )
        if m_issuer:
            issuer_name = re.sub(r"\s+", " ", m_issuer.group(1)).strip(" ,;:-")
            if issuer_name:
                issuer_prefix = f"Эмитент (чьи акции): {issuer_name} | "

        # Для Schedule 13D/13G сразу переходим к блоку с именем крупного акционера и его % доли
        m_person = re.search(r"1\s+Names?\s+of\s+Reporting\s+Persons?", text, flags=re.I)
        if m_person:
            text = text[m_person.start() :]
        else:
            m_cusip = re.search(r"CUSIP\s+Number(?:\(s\))?\s*:", text, flags=re.I)
            if m_cusip:
                text = text[m_cusip.start() :]
        return (issuer_prefix + text.strip())[:max_chars]

    if form_u in SEC_DILUTION_FORMS:
        # Для S-3 / 424B5 / 424B7 переходим к шапке проспекта с объёмом акций / суммой размещения
        m_prosp = re.search(r"\bPROSPECTUS\s+SUPPLEMENT\b|\bPROSPECTUS\b|\bThis\s+prospectus", text, flags=re.I)
        if m_prosp and m_prosp.start() < 2500:
            text = text[m_prosp.start() :]
        return text.strip()[:max_chars]

    # Для 8-K/6-K стараемся сразу перейти к разделу Item X.XX (суть события)
    match = re.search(r"\bItem\s+[1-8]\.\d{2}\b", text, flags=re.I)
    if match:
        text = text[match.start() :]
    # Отрезаем хвостовой юридический блок SIGNATURES
    sig_match = re.search(r"\bSIGNATURES\b\s+Pursuant to the requirements", text, flags=re.I)
    if sig_match and sig_match.start() > 180:
        text = text[: sig_match.start()]
    return text.strip()[:max_chars]


def _try_fetch_sec_exhibit99(cik_int, acc_nodash, sec_headers, max_chars=MAX_TEXT_CHARS):
    """Если 8-K ссылается на Exhibit 99.1 (пресс-релиз) — ищем сначала именно 99.1, затем остальные 99.x."""
    index_url = f"https://www.sec.gov/Archives/edgar/data/{cik_int}/{acc_nodash}/index.json"
    try:
        raw = _http_get_text(index_url, headers=sec_headers, timeout=10, max_bytes=131072)
        items = json.loads(raw).get("directory", {}).get("item", [])
        candidates = []
        for entry in items:
            name = entry.get("name", "")
            low = name.lower()
            if ("99" in low or "ex99" in low) and low.endswith((".htm", ".html")):
                is_99_1 = bool(re.search(r"99[\-_.]?1\b|ex99[\-_.]?1", low))
                candidates.append((0 if is_99_1 else 1, name))
        candidates.sort()
        for _, name in candidates:
            ex_url = f"https://www.sec.gov/Archives/edgar/data/{cik_int}/{acc_nodash}/{name}"
            ex_html = _http_get_text(ex_url, headers=sec_headers, timeout=20)
            ex_text = _strip_html(ex_html)
            if len(ex_text) > 200:
                return ex_text[:max_chars]
    except Exception:
        pass
    return ""


def fetch_sec_filings(company, max_age_days=7, max_items=3):
    """Забираем официальные раскрытия SEC EDGAR (8-K, 6-K, 10-Q, 10-K, 20-F) + текст документа."""
    cik = company.get("sec_cik")
    if not cik:
        return []

    sec_headers = {"User-Agent": SEC_USER_AGENT, "Accept": "application/json"}
    sub_url = f"https://data.sec.gov/submissions/CIK{cik}.json"
    raw = _http_get_text(sub_url, headers=sec_headers, timeout=12, max_bytes=None)
    recent = json.loads(raw).get("filings", {}).get("recent", {})

    forms = recent.get("form") or []
    filing_dates = recent.get("filingDate") or []
    accept_dts = recent.get("acceptanceDateTime") or []
    accessions = recent.get("accessionNumber") or []
    primary_docs = recent.get("primaryDocument") or []
    items_list = recent.get("items") or []

    cutoff_ts = time.time() - max_age_days * 86400
    cik_int = int(cik)
    results = []

    # Сканируем до 80 последних подач, чтобы пачка мелких Form 4 за неделю не вытеснила 8-K/424B5/13D
    for i in range(min(80, len(forms))):
        form = (forms[i] or "").strip().upper()
        if form not in SEC_IMPORTANT_FORMS:
            continue

        fdate = filing_dates[i] if i < len(filing_dates) else ""
        acc_dt = accept_dts[i] if i < len(accept_dts) else ""
        ts = _parse_sec_timestamp(acc_dt, fdate)
        if ts < cutoff_ts:
            continue

        acc = accessions[i] if i < len(accessions) else ""
        doc = primary_docs[i] if i < len(primary_docs) else ""
        if not acc or not doc:
            continue

        raw_items = items_list[i] if i < len(items_list) else []
        if isinstance(raw_items, str):
            codes = [c.strip() for c in raw_items.split(",") if c.strip()]
        elif isinstance(raw_items, list):
            codes = [str(c).strip() for c in raw_items if str(c).strip()]
        else:
            codes = []

        # Подбираем понятное описание пунктов 8-K или типа формы размытия/13D/13G
        meaningful_codes = [c for c in codes if c != "9.01"] or codes
        item_notes = [SEC_ITEM_LABELS[c] for c in meaningful_codes if c in SEC_ITEM_LABELS]
        form_label = SEC_FORM_LABELS.get(form, "")
        if item_notes:
            desc_part = ", ".join(dict.fromkeys(item_notes[:2]))
            title = f"{company['name']}: SEC Form {form} ({fdate}) — {desc_part}"
        elif form_label:
            title = f"{company['name']}: SEC {form} ({fdate}) — {form_label}"
        else:
            title = f"{company['name']}: официальный отчёт SEC Form {form} ({fdate})"

        acc_nodash = acc.replace("-", "")
        link = f"https://www.sec.gov/Archives/edgar/data/{cik_int}/{acc_nodash}/{doc}"

        is_earnings_doc = form in ("10-Q", "10-K", "20-F") or "2.02" in codes
        if is_earnings_doc:
            text_limit = MAX_REPORT_CHARS
        elif form in SEC_WHALE_FORMS or form in SEC_DILUTION_FORMS:
            text_limit = 2600
        else:
            text_limit = MAX_TEXT_CHARS

        snippet = ""
        try:
            time.sleep(0.15)
            doc_html = _http_get_text(link, headers={"User-Agent": SEC_USER_AGENT}, timeout=20)
            snippet = _extract_sec_body(doc_html, form=form, max_chars=text_limit)
            # Для 8-K с отчётностью (2.02), пресс-релизом (7.01) или ссылкой на Exhibit 99.1
            # стараемся вытащить сам текст пресс-релиза из Exhibit 99.1 — там все реальные цифры
            wants_exhibit = form.startswith("8-K") and (
                "99.1" in snippet or "2.02" in codes or "7.01" in codes
            )
            if wants_exhibit:
                ex_text = _try_fetch_sec_exhibit99(
                    cik_int, acc_nodash, sec_headers, max_chars=text_limit
                )
                if ex_text:
                    snippet = f"Пресс-релиз (SEC Exhibit 99.1): {ex_text}"[:text_limit]
        except Exception:
            snippet = title

        short_form = form.replace("SCHEDULE ", "SC ")
        item_dict = {
            "title": title,
            "link": link,
            "source": f"SEC {short_form}",
            "snippet": snippet or title,
            "timestamp": ts,
            "is_official": True,
            "custom_id": f"{company['ticker']}:sec:{acc}",
        }
        if is_earnings_doc:
            item_dict["event_hint"] = "earnings"
        results.append(item_dict)
        if len(results) >= max_items:
            break

    return results


def fetch_mfn_releases(company, max_age_days=7, max_items=3):
    """Забираем официальные пресс-релизы Nasdaq Stockholm через MFN.se + полный текст релиза."""
    rss_url = company.get("mfn_rss")
    if not rss_url:
        return []

    raw_xml = _http_get_text(rss_url, timeout=12, max_bytes=None)
    root = ET.fromstring(raw_xml.encode("utf-8"))
    cutoff_ts = time.time() - max_age_days * 86400

    results = []
    for item in root.findall("./channel/item"):
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        pub_date = (item.findtext("pubDate") or "").strip()
        rss_desc = _strip_html(item.findtext("description"))

        try:
            ts = email.utils.parsedate_to_datetime(pub_date).timestamp()
        except Exception:
            ts = 0.0

        if not title or not link or ts < cutoff_ts:
            continue

        event_hint = (
            "earnings"
            if EARNINGS_RE.search(title)
            else ("speech" if SPEECH_RE.search(title) else None)
        )
        text_limit = MAX_REPORT_CHARS if event_hint == "earnings" else (
            3000 if event_hint == "speech" else MAX_TEXT_CHARS
        )

        body_text = ""
        try:
            time.sleep(0.2)
            page_html = _http_get_text(link, timeout=20)
            parser = _ClassBlockTextExtractor("mfn-body")
            parser.feed(page_html)
            body_text = parser.get_text()[:text_limit]
        except Exception:
            body_text = ""

        snippet = body_text if len(body_text) >= 80 else (rss_desc or title)
        entry = {
            "title": title,
            "link": link,
            "source": "MFN · Nasdaq Stockholm",
            "snippet": snippet[:text_limit],
            "timestamp": ts,
            "is_official": True,
            "custom_id": f"{company['ticker']}:mfn:{link.rstrip('/').split('/')[-1].lower()}",
        }
        if event_hint:
            entry["event_hint"] = event_hint
        results.append(entry)
        if len(results) >= max_items:
            break

    return results


def fetch_catl_releases(company, max_age_days=7, max_items=3):
    """Забираем официальные пресс-релизы с пресс-центра CATL (catl.com/en/news/) + текст статьи."""
    list_url = company.get("catl_news_url")
    if not list_url:
        return []

    list_html = _http_get_text(list_url, timeout=12)
    cutoff_ts = time.time() - max_age_days * 86400
    seen_paths = set()
    results = []

    for match in re.finditer(r'href="(/en/news/\d+\.html)"[^>]*>(.*?)</a>', list_html, flags=re.S | re.I):
        rel_path = match.group(1)
        if rel_path in seen_paths:
            continue
        raw_label = _strip_html(match.group(2))
        if len(raw_label) < 15:
            continue
        seen_paths.add(rel_path)

        # На странице списка дата обычно идёт в формате MM/DD/YYYY в конце ссылки
        date_m = re.search(r"(\d{2}/\d{2}/20\d{2})\s*$", raw_label)
        ts = 0.0
        title = raw_label
        if date_m:
            try:
                dt = datetime.strptime(date_m.group(1), "%m/%d/%Y").replace(
                    hour=12, minute=0, tzinfo=timezone.utc
                )
                ts = dt.timestamp()
                title = raw_label[: date_m.start()].strip()
            except Exception:
                ts = 0.0

        if ts and ts < cutoff_ts:
            continue

        event_hint = (
            "earnings"
            if EARNINGS_RE.search(title)
            else ("speech" if SPEECH_RE.search(title) else None)
        )
        text_limit = MAX_REPORT_CHARS if event_hint == "earnings" else (
            3000 if event_hint == "speech" else MAX_TEXT_CHARS
        )

        link = f"https://www.catl.com{rel_path}"
        body_text = ""
        try:
            time.sleep(0.2)
            art_html = _http_get_text(link, timeout=20)
            if not ts:
                dm2 = re.search(
                    r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+\d{1,2},?\s+20\d{2}",
                    art_html,
                    flags=re.I,
                )
                if dm2:
                    cleaned_d = dm2.group(0).replace(",", "")
                    for fmt in ("%B %d %Y", "%b %d %Y"):
                        try:
                            ts = datetime.strptime(cleaned_d, fmt).replace(
                                hour=12, tzinfo=timezone.utc
                            ).timestamp()
                            break
                        except Exception:
                            pass
            if ts < cutoff_ts:
                continue

            paragraphs = [
                _strip_html(p)
                for p in re.findall(r"<p[^>]*>(.*?)</p>", art_html, flags=re.S | re.I)
            ]
            paragraphs = [p for p in paragraphs if len(p) > 40]
            body_text = " ".join(paragraphs)[:text_limit]
        except Exception:
            if ts < cutoff_ts:
                continue

        entry = {
            "title": title,
            "link": link,
            "source": "CATL Official",
            "snippet": body_text or title,
            "timestamp": ts,
            "is_official": True,
            "custom_id": f"{company['ticker']}:catl:{rel_path}",
        }
        if event_hint:
            entry["event_hint"] = event_hint
        results.append(entry)
        if len(results) >= max_items:
            break

    return results


def fetch_official_news(company, max_age_days=7):
    """Единая точка сбора официальных первоисточников для любой из 14 компаний портфеля."""
    items = []
    if company.get("sec_cik"):
        try:
            items.extend(fetch_sec_filings(company, max_age_days=max_age_days))
        except Exception as err:
            print(f"    [{company['ticker']}] SEC EDGAR временно недоступен ({err})")

    if company.get("mfn_rss"):
        try:
            items.extend(fetch_mfn_releases(company, max_age_days=max_age_days))
        except Exception as err:
            print(f"    [{company['ticker']}] MFN.se временно недоступен ({err})")

    if company.get("catl_news_url"):
        try:
            items.extend(fetch_catl_releases(company, max_age_days=max_age_days))
        except Exception as err:
            print(f"    [{company['ticker']}] CATL Official временно недоступен ({err})")

    items.sort(key=lambda x: x.get("timestamp", 0), reverse=True)
    return items
