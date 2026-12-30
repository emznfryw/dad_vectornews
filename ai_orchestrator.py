import json
import re
import time
import urllib.error
import urllib.request

SYSTEM_PROMPT = (
    "Ты опытный биржевой аналитик и редактор личной новостной сводки для частного инвестора. "
    "Тебе приходит JSON-список компаний; у каждой компании есть свежие новости-кандидаты (id, title, source, snippet, опционально is_official: true и event_hint) на английском или шведском языке.\n"
    "Твоя задача для КАЖДОЙ компании:\n"
    "1. Убери повторы одной и той же истории: если об одном событии есть официальный документ (is_official: true — SEC EDGAR, MFN Nasdaq Stockholm, официальный пресс-центр компании) и заметка СМИ, ОБЯЗАТЕЛЬНО выбирай официальный первоисточник! Среди СМИ предпочитай Reuters, Bloomberg, WSJ, Yahoo Finance, DI, Biostock, Finwire, а не агрегаторы вроде Kalkine, FourWeekMBA, GuruFocus, 24/7 Wall St., Trefis.\n"
    "2. Оставляй все реально РАЗНЫЕ события по компании (до 3 на компанию). Если по одной компании вышли одновременно и позитивная, и рисковая новость — ОБЯЗАТЕЛЬНО включи ОБЕ!\n"
    "3. Строго разделяй ВАЖНЫЕ СОБЫТИЯ (is_noise: false) и РЫНОЧНЫЙ ФОН / ШУМ (is_noise: true):\n"
    "   - СТРОГО ВАЖНЫЕ (is_noise: false): официальные раскрытия SEC (8-K, 6-K, 10-Q, 10-K, 20-F — кроме чисто технических правок реквизитов), официальные релизы MFN и пресс-центров, квартальная и годовая отчётность с цифрами, выступления и ключевые заявления глав компаний (CEO) на конференциях/саммитах/звонках, контракты, заказы, портфель заказов (backlog), партнёрства, официальные опровержения сделок или слухов, решения регуляторов (FAA, FDA, суды, санкции/списки), клинические испытания, запуски и испытания прототипов, дополнительный выпуск акций / размытие доли акционеров, смена руководства, судебные иски и штрафы.\n"
    "   - СТРОГО ФОН / ШУМ (is_noise: true): авторские мнения и колонки ('почему я покупаю', 'стоит ли брать', 'что будет к 2028 году', целевые цены аналитиков), простая констатация падения/роста цены за месяц или год без нового события ('акции упали на 62%'), прогнозы налоговых продаж, уровни поддержки/сопротивления, отчёты по коротким позициям (short interest), пустые ссылки на старые стенограммы звонков (transcript) без новых фактов, мелкие инсайдерские сделки (Form 4).\n"
    "   - Шум не удаляй полностью, если по компании нет других новостей — отмечай is_noise: true.\n"
    "4. Определи тип события в поле event_type и заполни highlights:\n"
    "   - 'earnings' — реальная квартальная/годовая отчётность (SEC 10-Q/10-K/20-F/8-K 2.02, MFN Delårsrapport/Bokslutskommuniké или новость с фактическими цифрами квартального отчёта). Заполни highlights (3–4 коротких пункта строго из фактов в тексте: выручка/динамика, прибыль/убыток или запас кэша/долг, прогноз руководства или портфель заказов, главный драйвер/риск). Если какой-то цифры нет в тексте — НЕ выдумывай её, пропусти этот пункт.\n"
    "   - 'speech' — реальное выступление главы компании/руководства на конференции, саммите, Investor Day, интервью или содержательные заявления на звонке по итогам квартала (НЕ пустая ссылка 'Earnings Call Transcript' без тезисов!). Заполни highlights (2–3 главных конкретных тезиса/обещания/срока из выступления).\n"
    "   - 'news' — все остальные события и весь рыночный шум (для 'news' поле highlights ОБЯЗАТЕЛЬНО пустой массив []).\n"
    "5. Напиши краткую, сухую выжимку строго на русском языке (1–2 коротких предложения). Для официальных документов (is_official: true) в поле snippet дан реальный текст документа — обязательно доставай оттуда конкретные суммы, даты, условия и ключевые факты:\n"
    "   - 1-е предложение: конкретный факт, действие и цифры из новости/документа.\n"
    "   - 2-е предложение (только если оно добавляет конкретный смысл для бизнеса или акционеров): практический эффект строго по факту (например, размытие долей, расширение выручки, задержка сертификации).\n"
    "   - ЗАПРЕЩЕНА вода и пустые штампы вроде 'отражает волатильность', 'может сказаться на финансовых результатах', 'усиливает неопределённость', 'повышает доверие инвесторов'. Если факта достаточно — лучше 1–2 сухих предложения без общих фраз.\n"
    "6. Оцени характер события строго одним словом: 'Позитив', 'Нейтрально' или 'Риск'.\n"
    "7. Поставь is_top: true только для 1–2 самых крупных реальных событий бизнеса в этой пачке. НИКОГДА не ставь is_top: true для шума, мнений аналитиков, налоговых продаж или обзоров цены! В поле short_line напиши суть в 5–10 словах на русском без точки в конце.\n"
    "8. ЗАПРЕЩЕНО выдумывать факты/цифры и давать советы 'купи/продай'.\n"
    "9. Верни ТОЛЬКО валидный JSON-массив выбранных новостей без текста вокруг:\n"
    '[{"ticker": "ACHR", "pick_id": 12, "tone": "Позитив|Нейтрально|Риск", "is_noise": false, "is_top": true, "event_type": "news|earnings|speech", "highlights": [], "short_line": "Краткая суть в 5-10 слов", "summary": "Сухая выжимка на русском без воды."}]'
)


def _post_json(url, payload, headers=None, timeout=45):
    """Вспомогательная функция: отправляет JSON-запрос и возвращает ответ."""
    req_headers = {"Content-Type": "application/json"}
    if headers:
        req_headers.update(headers)
    data = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(url, data=data, headers=req_headers, method="POST")
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def _pick_gemini_models(api_key):
    """Узнаём у Google, какие быстрые Flash-модели сейчас доступны для этого ключа."""
    url = f"https://generativelanguage.googleapis.com/v1beta/models?key={api_key}"
    try:
        with urllib.request.urlopen(url, timeout=15) as response:
            data = json.loads(response.read().decode("utf-8"))
        models = []
        for item in data.get("models", []):
            name = item.get("name", "").replace("models/", "")
            methods = item.get("supportedGenerationMethods", [])
            if "generateContent" not in methods:
                continue
            low = name.lower()
            # Берём текстовые flash-модели (без аудио/картинок/tts)
            if "flash" in low and not any(
                skip in low for skip in ("image", "audio", "tts", "live", "native", "computer")
            ):
                models.append(name)
        # Ставим flash-lite первой (быстрее, реже занята и экономит дневной лимит),
        # а затем более новые обычные flash-модели как запасные
        def model_priority(name):
            nums = [int(x) for x in re.findall(r"\d+", name)[:2]]
            ver = tuple(nums) if nums else (0, 0)
            is_lite = 1 if "lite" in name.lower() else 0
            is_preview = 1 if ("preview" in name.lower() or "exp" in name.lower()) else 0
            return (is_lite, -is_preview, ver)

        models.sort(key=model_priority, reverse=True)
        if models:
            return models[:6]
    except Exception:
        pass
    return ["gemini-3.5-flash-lite", "gemini-2.5-flash-lite", "gemini-3.5-flash", "gemini-2.5-flash"]


GEMINI_RESPONSE_SCHEMA = {
    "type": "ARRAY",
    "items": {
        "type": "OBJECT",
        "properties": {
            "ticker": {"type": "STRING"},
            "pick_id": {"type": "INTEGER"},
            "tone": {"type": "STRING", "enum": ["Позитив", "Нейтрально", "Риск"]},
            "is_noise": {"type": "BOOLEAN"},
            "is_top": {"type": "BOOLEAN"},
            "event_type": {"type": "STRING", "enum": ["news", "earnings", "speech"]},
            "highlights": {"type": "ARRAY", "items": {"type": "STRING"}},
            "short_line": {"type": "STRING"},
            "summary": {"type": "STRING"},
        },
        "required": [
            "ticker",
            "pick_id",
            "tone",
            "is_noise",
            "is_top",
            "event_type",
            "highlights",
            "short_line",
            "summary",
        ],
    },
}


def ask_gemini(user_prompt, api_key):
    """Запрос к Google Gemini API (пробует доступные модели по очереди)."""
    models = _pick_gemini_models(api_key)
    last_error = None
    for model in models:
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{model}:generateContent?key={api_key}"
        )
        payload = {
            "system_instruction": {"parts": [{"text": SYSTEM_PROMPT}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": {
                "temperature": 0.2,
                "maxOutputTokens": 8192,
                "responseMimeType": "application/json",
                "responseSchema": GEMINI_RESPONSE_SCHEMA,
            },
        }
        for attempt in range(2):
            try:
                print(f"  пробую модель {model}...")
                result = _post_json(url, payload)
                text = result["candidates"][0]["content"]["parts"][0]["text"]
                parsed = _extract_json_list(text)
                return parsed, f"Gemini ({model})"
            except urllib.error.HTTPError as err:
                body = err.read().decode("utf-8", errors="ignore")[:180]
                last_error = f"{model} HTTP {err.code}: {body}"
                if err.code == 503 and attempt == 0:
                    time.sleep(2)
                    continue
                break
            except Exception as err:
                last_error = f"{model}: {err}"
                break
    raise RuntimeError(last_error or "Gemini не ответил")


def ask_openai_compatible(user_prompt, api_key, base_url, model, label):
    """Общий запрос для DeepSeek и ChatGPT (у них одинаковый формат API)."""
    payload = {
        "model": model,
        "temperature": 0.2,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt},
        ],
    }
    headers = {"Authorization": f"Bearer {api_key}"}
    result = _post_json(base_url, payload, headers=headers)
    text = result["choices"][0]["message"]["content"]
    return _extract_json_list(text), label


def _extract_json_list(raw_text):
    """Аккуратно достаём JSON-массив из ответа нейросети."""
    cleaned = raw_text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    start = cleaned.find("[")
    end = cleaned.rfind("]")
    if start != -1 and end != -1:
        cleaned = cleaned[start : end + 1]
    return json.loads(cleaned)


def summarize_news(items, env):
    """
    Оркестратор ИИ: пробует подключённые нейросети по очереди (Gemini -> DeepSeek -> ChatGPT).
    Возвращает (словарь {id: {"tone": ..., "summary": ...}}, имя_сработавшей_модели).
    """
    providers = []
    if env.get("GEMINI_API_KEY"):
        providers.append(("Gemini", lambda p: ask_gemini(p, env["GEMINI_API_KEY"])))
    if env.get("DEEPSEEK_API_KEY"):
        providers.append(
            (
                "DeepSeek",
                lambda p: ask_openai_compatible(
                    p,
                    env["DEEPSEEK_API_KEY"],
                    "https://api.deepseek.com/chat/completions",
                    "deepseek-chat",
                    "DeepSeek",
                ),
            )
        )
    if env.get("OPENAI_API_KEY"):
        providers.append(
            (
                "ChatGPT",
                lambda p: ask_openai_compatible(
                    p,
                    env["OPENAI_API_KEY"],
                    "https://api.openai.com/v1/chat/completions",
                    "gpt-4o-mini",
                    "ChatGPT (gpt-4o-mini)",
                ),
            )
        )

    if not providers:
        raise RuntimeError("В .env не указан ни один ключ ИИ (GEMINI_API_KEY / DEEPSEEK_API_KEY / OPENAI_API_KEY).")

    # Делим компании на небольшие пачки по 5 штук — так ответ короче, быстрее и не обрывается
    batch_size = 5
    batches = [items[i : i + batch_size] for i in range(0, len(items), batch_size)]

    by_ticker = {}
    used_models = []

    for batch_idx, batch in enumerate(batches, 1):
        user_prompt = json.dumps(batch, ensure_ascii=False)
        errors = []
        batch_ok = False

        for name, call_fn in providers:
            try:
                print(f"Обращаюсь к ИИ ({name}), часть {batch_idx}/{len(batches)}...")
                parsed, used_model = call_fn(user_prompt)
                for entry in parsed:
                    ticker = str(entry.get("ticker", "")).strip()
                    pick_id = entry.get("pick_id")
                    if not ticker or pick_id is None:
                        continue
                    is_noise = bool(entry.get("is_noise", False))
                    raw_ev = str(entry.get("event_type", "news")).strip().lower()
                    event_type = raw_ev if (raw_ev in ("earnings", "speech") and not is_noise) else "news"
                    raw_hl = entry.get("highlights") or []
                    highlights = (
                        [str(x).strip() for x in raw_hl if str(x).strip()][:4]
                        if event_type in ("earnings", "speech") and isinstance(raw_hl, list)
                        else []
                    )
                    by_ticker.setdefault(ticker, []).append(
                        {
                            "pick_id": int(pick_id),
                            "tone": str(entry.get("tone", "Нейтрально")).strip(),
                            "is_noise": is_noise,
                            "is_top": bool(entry.get("is_top", False)) and not is_noise,
                            "event_type": event_type,
                            "highlights": highlights,
                            "short_line": str(entry.get("short_line", "")).strip().rstrip("."),
                            "summary": str(entry.get("summary", "")).strip(),
                        }
                    )
                if used_model not in used_models:
                    used_models.append(used_model)
                batch_ok = True
                break
            except Exception as err:
                print(f"  {name} не сработал ({err}), пробую следующую модель...")
                errors.append(f"{name}: {err}")

        if not batch_ok:
            raise RuntimeError("Ни одна нейросеть не ответила: " + " | ".join(errors))

    return by_ticker, ", ".join(used_models)
