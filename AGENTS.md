# VectorNews (`dad_vectornews`)

## Что это за проект
**VectorNews** — личный новостной Telegram-бот + **Telegram Mini App** в стиле Private Banking. Подарок отцу на Новый год (отец живёт в **Стокгольме**, CET/CEST) и первый проект владельца в портфолио.
- Папка проекта: `/Users/nikolay/antigravity/dad_vectornews`
- Публичный GitHub: `https://github.com/emznfryw/dad_vectornews` (ветка `main`, GitHub Pages из `/docs`)
- Живой Mini App: `https://emznfryw.github.io/dad_vectornews/`
- Имя бота в Telegram: `VectorNews`

## Стиль работы и договорённости с владельцем
- Владелец без опыта в программировании, Python и бирже — объяснять простыми словами на русском, спокойно и по делу, без воды и лишнего жаргона.
- **Стек:** строго стандартная библиотека Python (`urllib`, `xml`, `json`, `html.parser`, `zoneinfo`) — **ноль сторонних пакетов** (`pip` не ставить).
- **Секреты:** НИКОГДА не открывать, не читать и не выводить `.env`, токены и API-ключи.
- **Git и облако:** GitHub Actions сам коммитит `seen.json`, `weekly_archive.json` и `docs/data.json` 4 раза в день. Перед любыми правками/коммитами всегда делать `git fetch origin` (и `git pull --ff-only origin main`), чтобы не ловить конфликты. После коммита напоминать владельцу нажать **Sync Changes** в VS Code.
- **Точность и баги:** позиция строгого биржевого инвестора — ничего не додумывать, все цифры и источники проверять вживую. Мелкие баги по пути чинить сразу и отчитываться; крупные архитектурные решения — сначала обсудить с владельцем.

## Отслеживаемый портфель (14 компаний, 5 групп)
1. **Авиация и космос ($):** `ACHR` (Archer Aviation), `BA` (Boeing), `EVEX` (Eve Air Mobility), `EVTL` (Vertical Aerospace), `SPCE` (Virgin Galactic), `SPCX` (SpaceX, Nasdaq).
2. **Дроны, роботы и ИИ ($):** `PLTR` (Palantir), `UMAC` (Unusual Machines), `XTND` (XTEND AI Robotics, NYSE).
3. **Технологии и телеком ($):** `ORCL` (Oracle), `T` (AT&T).
4. **Биотех (kr, Nasdaq Stockholm):** `ACTI` (`ACTI.ST`), `XBRANE` (`XBRANE.ST`).
5. **Аккумуляторы (€, Frankfurt):** `CATL` (`C7A0.F`, в TradingView `SZSE:300750`).

## Файлы проекта и текущая архитектура
- `companies.py` — 14 компаний: тикеры Yahoo (`quote_symbol`), TradingView (`tv_symbol`), `sec_cik`, `mfn_rss`, `mfn_page`, `catl_news_url`, языки Google News (`en-US` + `sv` для Швеции), русские досье (`profile`).
- `official_sources.py` — официальные первоисточники с чтением полного текста (без API-ключей):
  - **SEC EDGAR** (11 бумаг США, User-Agent: `VectorNewsResearch nikolay.vectornews@gmail.com`): формы `8-K`, `8-K/A`, `6-K`, `10-Q`, `10-K`, `20-F`, допэмиссии/размытие `S-3`, `S-3ASR`, `F-3`, `424B5`, `424B7`, крупные доли >5% `SCHEDULE 13D/13G`, `SC 13D/13G`. Автоматически вытягивает `Exhibit 99.1` (с приоритетом именно `99.1`), для `13D/13G` добавляет префикс `Эмитент (чьи акции): ...` (чтобы не путать, когда `BA` или `UMAC` сами покупают долю в другой компании), глубина сканирования — 80 последних подач.
  - **MFN.se** (`ACTI`, `XBRANE`): официальные релизы Nasdaq Stockholm + парсер `.mfn-body`.
  - **CATL Official** (`catl.com/en/news/`): официальные пресс-релизы.
- `earnings_calendar.py` — календарь ближайших отчётов (Earnings, 0% ИИ, кэш 1 раз в день в `docs/data.json`):
  - Для `ACTI` и `XBRANE` — официальный календарь MFN.se (`<table class="table-calender">`, отсекает `Årsstämma`).
  - Для США и `CATL` — единый запрос TradingView Global Scanner (`time in (-1, 1)` → подтверждён с сессией; `time == 0` → честно `Ориентировочно`). Период пишется как `период до фев 2027` без гадания по фискальному году (важно для Oracle).
- `ai_orchestrator.py` — оркестратор ИИ (`Gemini` → `DeepSeek` → `ChatGPT`, приоритет `flash-lite`, строгие JSON-схемы):
  - `summarize_news()`: учитывает `already_sent` (темы за 3 дня против междневных дублей), приоритет официальных документов, разделение «Важное» / «Фон», `event_type` (`news` | `earnings` | `speech`) и буллиты `highlights`.
  - `summarize_weekly_digest()`: 1 лёгкий запрос по воскресеньям для 2-строчного резюме недели (с контекстом бенчмарков) и 3–5 главных сюжетов недели по `pick_id`.
- `news_bot.py` — главный конвейер:
  - Сбор новостей: Официальные → деловой Yahoo Finance RSS (прямые ссылки + апгрейд редиректов Google News) → Google News RSS (EN+SE, фильтр по границам слова `matches_must_have`) → низкосигнальные блоги (`Trefis`, `Motley Fool`, `Stocktwits` и др.) в хвосте.
  - Хронологическая FIFO-память `seen.json` (1000 записей) + 14-дневный архив `weekly_archive.json` + защита от дублей `already_sent` (3 дня) и защита от одинаковых карточек в 48ч.
  - Котировки Yahoo `v8/finance/chart` (3 мес, в поясе самой биржи `exchangeTimezoneName`, 1 повтор при сбое): `price`, `change_pct`, `52W`, `trading_start/end`, объём к среднему за 20 дней (`volume`, `avg_volume_20d`, `volume_ratio`, `volume_partial`, `volume_signal`, `turnover` — с синхронизацией `regularMarketVolume` для Франкфурта).
  - 5 рыночных ориентиров (`S&P 500`, `Nasdaq`, `OMXS30`, `USD/SEK`, `EUR/SEK`) за `1Д`, `1М` и неделю close-to-close (0% ИИ).
  - Еженедельная воскресная сводка (`--weekly` / `--weekly-preview` / воскресенье 19:00 CET/CEST) с точным расчётом close-to-close (учитывает разные праздники США и Европы), защитой от повторной отправки (`week_id` + `sent`), напоминанием об отчётах на 14 дней и запасным режимом на Python.
  - Дневные и воскресные сообщения в Telegram со строкой рынка и радаром аномального объёма (`≥ 2.0×`).
- `docs/index.html` — Private Banking Telegram Mini App:
  - 3 вкладки (**Брифинг**, **Портфель**, **Фон**) + отдельный экран **Компании** (`#tab-asset`).
  - Живая полоса тикеров + полоса **Рынок и валюты** с переключателем **`1Д / 1М`** (`S&P 500`, `Nasdaq`, `OMXS30` | `USD/SEK`, `EUR/SEK`).
  - Карточка **«Итоги недели»** (раскрыта в воскресенье и первые 36ч, в будни свёрнута), **«Ключевое сегодня»**, карточки с бейджами `🏛 Официально`, `📊 Отчётность`, `🎙 Выступление`, `· Фон`.
  - На «Портфеле»: горизонтальная лента **«Ближайшие отчёты»**, спарклайны (цвет по 6-дневному тренду), бейджи объёма (`🔥 ≥2.5×`, `⚡ ≥1.6×`, `тонкий об.`).
  - На экране компании: интерактивный скраб-график `1Н/1М/3М`, статус биржи с временем среза, сравнение `vs Nasdaq/S&P/OMX` + точный мультипликативный пересчёт **`В SEK`**, визуальная шкала объёма к 20Д с оборотом в деньгах, карточка ближайшего отчёта, пометка `< $1`, алерт движения `±5%` без новостей (с привязкой к `market_ts` и учётом объёма).
- `.github/workflows/run_bot.yml` — автозапуск в облаке: 4 раза в день (`09:30`, `12:00`, `15:00`, `20:30` Стокгольм) + воскресенье `19:00` (Weekly Digest) с авто-переходом `CET ↔ CEST`; ручной запуск с выбором режима (`normal` | `weekly` | `refresh_quotes`); коммит `seen.json`, `weekly_archive.json`, `docs/data.json`.
- `.env` — локальные секреты (`BOT_TOKEN`, `CHAT_ID`, `GEMINI_API_KEY`, опционально `DEEPSEEK_API_KEY`, `OPENAI_API_KEY`).

## Команды проверки и запуска
```bash
# Проверка синтаксиса Python и JS в Mini App
python3 -m py_compile companies.py earnings_calendar.py official_sources.py ai_orchestrator.py news_bot.py
node -e 'const fs=require("fs"); const m=fs.readFileSync("docs/index.html","utf8").match(/<script>([\s\S]*?)<\/script>\s*<\/body>/); new Function(m[1]); console.log("JS OK");'

# Обычный запуск (с памятью повторов и проверкой тихого режима 22:00–08:30 CET)
python3 news_bot.py

# Тестовый запуск (без изменения seen.json)
python3 news_bot.py --test

# Тихое обновление котировок, объёмов, бенчмарков и дат отчётов (0 запросов к ИИ)
python3 news_bot.py --refresh-quotes

# Предпросмотр воскресной сводки без отправки в Telegram
python3 news_bot.py --weekly-preview

# Реальная отправка воскресной сводки в Telegram
python3 news_bot.py --weekly
```

## Что осталось сделать СЕЙЧАС (чек-лист к вручению подарка 31 декабря 2026)
1. **Перевыпустить `BOT_TOKEN` в `@BotFather`** (старый токен засветился на первом скриншоте в начале разработки): `@BotFather` → `/mybots` → `VectorNews` → `API Token` → `Revoke current token` → обновить локальный `.env` и GitHub Secret `BOT_TOKEN`.
2. **Новогоднее приветствие по `/start` + получение `CHAT_ID` отца:** создать простой скрипт `welcome_dad.py` (на встроенном `urllib` `getUpdates`), который владелец запустит на Mac в момент вручения — когда отец нажмёт `/start`, бот красиво поздравит его с Новым годом, пришлёт кнопку `◆ Открыть VectorNews` и выведет числовой `CHAT_ID` отца в терминале.
3. **Подключить `CHAT_ID` отца в GitHub Secrets** (уточнить у владельца: слать двоим через запятую `my_id,dad_id` или только отцу).
4. **Финальная проверка:** уточнить, совпадает ли `CATL` во Франкфурте (`C7A0.F`, €) с брокером отца, и при необходимости освежить текст новогодней памятки (handout).

## Отложенный бэклог (на январь, по желанию)
- Модальное окно (bottom-sheet) подробного чтения карточки новости в Mini App.
- Резервные ключи `DEEPSEEK_API_KEY` / `OPENAI_API_KEY` в GitHub Secrets.
- Опциональный перевод бейджа `EXECUTIVE BRIEF` → `ГЛАВНОЕ ЗА ДЕНЬ`.
- Опциональный лёгкий часовой «сторож» (0% ИИ): проверка свежих SEC/MFN-раскрытий и резких скачков `±10%` между плановыми выпусками.
