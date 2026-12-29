from datetime import datetime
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

from ai_orchestrator import summarize_news
from companies import COMPANIES

SEEN_FILE = "seen.json"
MAX_SEEN_ITEMS = 1000
CANDIDATES_PER_COMPANY = 5  # Сколько свежих новостей даём ИИ на разбор по каждой компании
TIMEZONE = ZoneInfo("Europe/Stockholm")
QUIET_START_HOUR = 22  # С 22:00 по Стокгольму бот молчит
QUIET_END_HOUR = 8     # До 08:30 по Стокгольму бот молчит
QUIET_END_MINUTE = 30

# Убираем только совсем пустые каталожные страницы (не новости), а рыночный шум оставляем с пометкой (ШУМ)
SKIP_PHRASES = [
    "stock price and data",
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


def load_seen():
    """Загружаем список уже отправленных новостей (память от повторов)."""
    if not os.path.exists(SEEN_FILE):
        return set()
    with open(SEEN_FILE, encoding="utf-8") as file:
        return set(json.load(file))


def save_seen(seen):
    """Сохраняем обновлённый список отправленных новостей (храним последние записи)."""
    trimmed = sorted(seen)[-MAX_SEEN_ITEMS:]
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


def fetch_news(company):
    """Ищем свежие новости по компании через Google News RSS (с повтором при 429)."""
    query = urllib.parse.quote(company["query"] + " when:7d")
    url = f"https://news.google.com/rss/search?q={query}&hl=en-US&gl=US&ceid=US:en"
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

    root = ET.fromstring(raw_xml)

    news = []
    for item in root.findall("./channel/item"):
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        pub_date = (item.findtext("pubDate") or "").strip()
        source = (item.findtext("source") or "").strip()
        snippet = clean_html(item.findtext("description"))[:180]

        title_lower = title.lower()
        if not any(word in title_lower for word in company["must_have"]):
            continue
        if any(bad in title_lower for bad in SKIP_PHRASES):
            continue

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

    news.sort(key=lambda x: x["timestamp"], reverse=True)
    return news


def send_telegram(token, chat_id, text):
    """Отправляем сообщение в Telegram (делим на части и повторяем при сбое сети)."""
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    for chunk in split_text(text, 3500):
        payload = urllib.parse.urlencode(
            {
                "chat_id": chat_id,
                "text": chunk,
                "parse_mode": "HTML",
                "disable_web_page_preview": "true",
            }
        ).encode("utf-8")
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


def split_text(text, limit):
    """Аккуратно режем длинный текст по абзацам, чтобы не превысить лимит Telegram."""
    parts = []
    current = ""
    for block in text.split("\n\n"):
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


def main():
    test_mode = "--test" in sys.argv
    force_mode = "--force" in sys.argv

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

    seen = set() if test_mode else load_seen()
    candidates_by_id = {}
    ai_input = []
    company_order = []

    print("Ищу важные новости по 14 компаниям (отсеиваю биржевой шум)...")
    for index, company in enumerate(COMPANIES):
        if index > 0:
            time.sleep(0.5)  # Маленькая пауза, чтобы Google News не ограничивал запросы
        try:
            items = fetch_news(company)
        except Exception as error:
            print(f"  {company['ticker']}: не удалось загрузить ({error})")
            continue

        fresh_candidates = []
        for item in items:
            news_id = f"{company['ticker']}:{item['title'].lower()}"
            if news_id in seen:
                continue
            cand_id = len(candidates_by_id)
            candidates_by_id[cand_id] = {
                "company": company,
                "item": item,
                "news_id": news_id,
            }
            fresh_candidates.append(
                {
                    "id": cand_id,
                    "title": item["title"],
                    "source": item["source"],
                    "snippet": item["snippet"],
                }
            )
            if len(fresh_candidates) >= CANDIDATES_PER_COMPANY:
                break

        if fresh_candidates:
            company_order.append(company)
            ai_input.append(
                {
                    "ticker": company["ticker"],
                    "company": company["name"],
                    "candidates": fresh_candidates,
                }
            )
        print(f"  {company['ticker']}: отобрано кандидатов — {len(fresh_candidates)}")

    if not ai_input:
        print("Новых значимых новостей пока нет — в Telegram ничего не отправляю.")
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
    sent_count = 0

    for block in ai_input:
        ticker = block["ticker"]
        if used_model is not None:
            choices = ai_choices.get(ticker, [])
            for choice in choices:
                pick_id = choice.get("pick_id")
                if pick_id not in candidates_by_id:
                    continue
                picked = candidates_by_id[pick_id]
                seen.add(picked["news_id"])
                sent_count += 1
                if choice.get("is_noise"):
                    noise_entries.append((picked, choice))
                else:
                    group = picked["company"]["group"]
                    important_by_group.setdefault(group, []).append((picked, choice))
                    important_flat.append((picked, choice))
        else:
            picked = candidates_by_id[block["candidates"][0]["id"]]
            seen.add(picked["news_id"])
            group = picked["company"]["group"]
            important_by_group.setdefault(group, []).append((picked, None))
            important_flat.append((picked, None))
            sent_count += 1

    if sent_count == 0:
        print("Новых новостей для отправки нет.")
        return

    lines = ["📰 <b>Сводка новостей по компаниям</b>"]

    # 1. Верхний блок «⚡ Главное сегодня» (до 3 самых важных событий)
    top_items = [pair for pair in important_flat if pair[1] and pair[1].get("is_top")]
    if not top_items:
        top_items = important_flat[:3]
    else:
        top_items = top_items[:3]

    if top_items and used_model is not None:
        top_lines = ["⚡ <b>Главное сегодня</b>"]
        for picked, ai_data in top_items:
            company = picked["company"]
            dot = format_tone_dot(ai_data["tone"])
            short = ai_data.get("short_line") or ai_data.get("summary", "").split(".")[0]
            top_lines.append(
                f"• <b>{company['name']} ({company['ticker']})</b> {dot} — {html.escape(short)}"
            )
        lines.append("\n".join(top_lines))

    # 2. Подробные важные новости по 5 группам
    for group, entries in important_by_group.items():
        lines.append(f"\n<b>— {html.escape(group)} —</b>")
        for picked, ai_data in entries:
            company = picked["company"]
            item = picked["item"]
            link = html.escape(item["link"], quote=True)
            source = html.escape(item["source"] or "Источник")

            if ai_data and ai_data.get("summary"):
                tone_label = format_tone(ai_data["tone"])
                summary_text = html.escape(ai_data["summary"])
                lines.append(
                    f"<b>{company['name']} ({company['ticker']})</b> — {tone_label}\n"
                    f"{summary_text}\n"
                    f'🔗 <a href="{link}">{source}</a>'
                )
            else:
                title = html.escape(item["title"])
                lines.append(
                    f"<b>{company['name']} ({company['ticker']})</b>\n"
                    f"{title}\n"
                    f'🔗 <a href="{link}">{source}</a>'
                )

    # 3. Рыночный шум — отдельным блоком в самом низу
    if noise_entries:
        lines.append("\n<b>— 🔇 Рыночный фон (ШУМ) —</b>")
        for picked, ai_data in noise_entries:
            company = picked["company"]
            item = picked["item"]
            link = html.escape(item["link"], quote=True)
            source = html.escape(item["source"] or "Источник")
            tone_label = format_tone(ai_data["tone"])
            summary_text = html.escape(ai_data["summary"])
            lines.append(
                f"<b>{company['name']} ({company['ticker']})</b> — {tone_label} · <b>(ШУМ)</b>\n"
                f"{summary_text}\n"
                f'🔗 <a href="{link}">{source}</a>'
            )

    lines.append(
        "<i>ℹ️ Сводка носит информационный характер и не является финансовым советом.</i>"
    )

    message = "\n\n".join(lines)
    for chat_id in chat_ids:
        send_telegram(token, chat_id, message)

    if not test_mode:
        save_seen(seen)
        print(f"Готово! Отправлено важных новостей: {sent_count}. Память обновлена ({SEEN_FILE}).")
    else:
        print(f"Тестовая сводка отправлена ({sent_count} важных новостей). Память {SEEN_FILE} не менял.")


if __name__ == "__main__":
    main()
