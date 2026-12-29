import json
import urllib.parse
import urllib.request

# 1. Читаем секретный ключ бота (BOT_TOKEN) из файла .env
token = ""
with open(".env", encoding="utf-8") as file:
    for line in file:
        if line.startswith("BOT_TOKEN="):
            token = line.split("=", 1)[1].strip().strip('"').strip("'")

if not token:
    print("В файле .env пока пусто. Вставь токен после BOT_TOKEN= и сохрани файл.")
    raise SystemExit

# 2. Спрашиваем у Telegram, кто писал боту, чтобы узнать номер чата (chat_id)
updates_url = f"https://api.telegram.org/bot{token}/getUpdates"
with urllib.request.urlopen(updates_url) as response:
    data = json.loads(response.read().decode("utf-8"))

if not data["result"]:
    print("Бот не видит сообщений. Открой своего бота в Telegram, нажми Старт (или напиши 'привет') и запусти скрипт снова.")
    raise SystemExit

chat_id = data["result"][-1]["message"]["chat"]["id"]

# 3. Отправляем сообщение «Привет! Я работаю» в этот чат
text = urllib.parse.quote("Привет! Я работаю")
send_url = f"https://api.telegram.org/bot{token}/sendMessage?chat_id={chat_id}&text={text}"
urllib.request.urlopen(send_url)

print("Готово! Сообщение отправлено. Твой CHAT_ID:", chat_id)
