import json
import re
import time
import urllib.error
import urllib.request

SYSTEM_PROMPT = (
    "Ты редактор личной новостной сводки для частного инвестора. "
    "Тебе приходит JSON-список компаний; у каждой компании есть свежие новости-кандидаты (id, title, source, snippet).\n"
    "Твоя задача для КАЖДОЙ компании:\n"
    "1. Просмотри все кандидаты, убери прямые повторы одной и той же истории (если два издания написали об одном событии — оставь 1 лучший вариант).\n"
    "2. Оставляй все реально РАЗНЫЕ события по компании (до 3 на компанию): НЕ выкидывай второстепенные события (заказы, партнерства, запуски, контракты, судебные новости, отчеты). Если по одной компании вышли одновременно и хорошая новость, и плохая/рисковая — ОБЯЗАТЕЛЬНО включи ОБЕ!\n"
    "3. Рыночный шум (уровни поддержки/сопротивления, короткие позиции, мнения аналитиков, обычные колебания цены без новой причины, мелкие сделки менеджеров) НЕ удаляй полностью, если по компании мало других новостей, а отмечай флагом is_noise: true.\n"
    "4. Для каждой выбранной новости напиши понятную выжимку на русском языке (2 коротких предложения):\n"
    "   - 1-е предложение: конкретный факт и цифры из новости.\n"
    "   - 2-е предложение: почему это важно для компании или спроса на её акции (строго на основе факта, без домыслов).\n"
    "5. Оцени характер события строго одним словом: 'Позитив', 'Нейтрально' или 'Риск'.\n"
    "6. Поставь is_top: true только для 1–2 самых крупных и важных событий в этом списке (никогда не ставь is_top: true для шума). В поле short_line напиши суть новости в 5–10 словах (для верхнего блока 'Главное сегодня').\n"
    "7. ЗАПРЕЩЕНО выдумывать факты/цифры и давать советы 'купи/продай'.\n"
    "8. Верни ТОЛЬКО валидный JSON-массив выбранных новостей без текста вокруг:\n"
    '[{"ticker": "ACHR", "pick_id": 12, "tone": "Позитив|Нейтрально|Риск", "is_noise": false, "is_top": true, "short_line": "Краткая суть в 5-10 слов", "summary": "Два коротких предложения на русском."}]'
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
            "short_line": {"type": "STRING"},
            "summary": {"type": "STRING"},
        },
        "required": ["ticker", "pick_id", "tone", "is_noise", "is_top", "short_line", "summary"],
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
                    by_ticker.setdefault(ticker, []).append(
                        {
                            "pick_id": int(pick_id),
                            "tone": str(entry.get("tone", "Нейтрально")).strip(),
                            "is_noise": bool(entry.get("is_noise", False)),
                            "is_top": bool(entry.get("is_top", False)),
                            "short_line": str(entry.get("short_line", "")).strip(),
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
