# VectorNews (`dad_vectornews`)

## Что это за проект
Telegram-бот для отца: собирает свежие новости по 14 компаниям (5 групп), убирает повторы и присылает короткую выжимку на русском со ссылками и оценкой (`Позитив` / `Нейтрально` / `Риск`, без финансовых советов).

## Стиль работы с владельцем
- Владелец без опыта в программировании — объяснять простыми словами, по 1 маленькому шагу, без лишних терминов.
- Зависимости: стараться держать на встроенном Python (`urllib`, `xml`, `json`), без тяжёлых пакетов.
- Никогда не читать и не выводить `.env`.

## Файлы проекта
- `companies.py` — 14 компаний по 5 группам (`ACHR`, `BA`, `EVEX`, `EVTL`, `SPCE`, `SPCX`/SpaceX, `PLTR`, `UMAC`, `XTND`/XTEND AI Robotics, `ORCL`, `T`/AT&T, `ACTI`, `XBRANE`, `CATL`).
- `ai_orchestrator.py` — оркестратор ИИ (`Gemini` → `DeepSeek` → `ChatGPT`), по умолчанию выбирает лёгкие `flash-lite` модели для экономии лимитов, все новости идут одним JSON-запросом.
- `news_bot.py` — сборщик Google News RSS + память от повторов (`seen.json`) + отправка в Telegram.
- `hello_bot.py` — первый тестовый скрипт проверки токена.
- `.env` — секреты (`BOT_TOKEN`, `CHAT_ID`, `GEMINI_API_KEY`, опционально `DEEPSEEK_API_KEY`, `OPENAI_API_KEY`).

## Команды запуска
- Обычный запуск (с памятью повторов): `python3 news_bot.py`
- Тестовый запуск (без изменения `seen.json`): `python3 news_bot.py --test`
- Проверка синтаксиса: `python3 -m py_compile companies.py ai_orchestrator.py news_bot.py`
