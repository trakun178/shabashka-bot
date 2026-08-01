import os
import re
import json
import base64
import httpx
from groq import Groq
from knowledge import get_channel_knowledge

groq_client = Groq(api_key=os.getenv("GROQ_API_KEY"))
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")

# Регулярка для поиска ссылок
URL_PATTERN = re.compile(
    r'(https?://\S+|www\.\S+|t\.me/\S+|tg://\S+|@\w{4,}|[a-zA-Z0-9-]+\.[a-zA-Z]{2,}\S*)',
    re.IGNORECASE
)

# Ключевые слова коммерции
COMMERCIAL_KEYWORDS = ["продам", "куплю", "сдам", "сдаю", "аренда", "сниму", "продажа", "купить", "продать"]

# Кэш для файла_id → base64 (чтобы не скачивать дважды при альбомах)
_file_cache = {}


async def _download_file(file_id: str, bot) -> bytes | None:
    """Скачивает файл из Telegram по file_id, с кэшированием."""
    if file_id in _file_cache:
        return _file_cache[file_id]
    try:
        file = await bot.get_file(file_id)
        if not file.file_path:
            return None
        # В webhook-режиме нужен полный URL
        url = file.file_path
        if not url.startswith('http'):
            url = f"https://api.telegram.org/file/bot{os.getenv('BOT_TOKEN')}/{url}"
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.get(url)
            resp.raise_for_status()
            data = resp.content
            _file_cache[file_id] = data
            return data
    except Exception as e:
        print(f"⚠️ Не удалось скачать файл {file_id}: {e}")
        return None


def _guess_mime(file_id: str) -> str:
    """Определяет MIME по расширению file_path (примерное)."""
    return "image/jpeg"


async def _classify_with_gemini(message_text: str, images: list[bytes], chat_id: int) -> dict | None:
    """
    Классификация через Gemini 2.5 Flash (видит фото + текст).
    images — список байтов фото.
    Возвращает {"category": ..., "reason": ...} или None при ошибке.
    """
    if not GEMINI_API_KEY:
        return None

    knowledge = await get_channel_knowledge(chat_id)

    parts = []

    # Добавляем фото
    for img_bytes in images:
        b64 = base64.b64encode(img_bytes).decode('utf-8')
        parts.append({
            "inline_data": {
                "mime_type": "image/jpeg",
                "data": b64
            }
        })

    # Добавляем текст запроса
    prompt = f"""Ты — ИИ-модератор чата "Шабашка DNR" (Донецк, Макеевка). Классифицируй сообщение.

База знаний о канале:
{knowledge}

КАТЕГОРИИ:
- SERVICE: человек предлагает свои услуги (мастер, ремонт, ногти, перевозки и т.д.). Фотографии выполняемых работ, инструменты, результаты работы = SERVICE.
- SEARCH: человек ищет мастера или работника.
- COMMERCIAL: реклама, ссылки на внешние ресурсы, слова "продам", "куплю", "сдам", "аренда", ссылки на другие каналы/сайты. Прайс-листы без контекста услуги, рекламные баннеры, логотипы компаний = COMMERCIAL.
- OTHER: прочее (болтовня, мемы, спам не по теме).

ВАЖНО:
- Любые ссылки (t.me, http, www, @username) = COMMERCIAL.
- Слова про продажу/покупку/аренду = COMMERCIAL.
- Если на фото видны выполненные работы (ремонт, строительство, маникюр и т.д.) = SERVICE.
- Если на фото рекламный баннер, логотип, прайс без контекста = COMMERCIAL.
- Фото инструментов или рабочих процессов = SERVICE.

Сообщение: "{message_text or '(фото без текста)'}"

Ответь СТРОГО в JSON-формате:
{{"category": "SERVICE|SEARCH|COMMERCIAL|OTHER", "reason": "краткое объяснение"}}"""
    parts.append({"text": prompt})

    try:
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.post(
                f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.0-flash:generateContent?key={GEMINI_API_KEY}",
                json={
                    "contents": [{"parts": parts}],
                    "generationConfig": {
                        "temperature": 0.2,
                        "responseMimeType": "application/json"
                    }
                }
            )
            resp.raise_for_status()
            result = resp.json()
            text = result["candidates"][0]["content"]["parts"][0]["text"]
            parsed = json.loads(text)
            return {
                "category": parsed.get("category", "OTHER"),
                "reason": parsed.get("reason", "")
            }
    except Exception as e:
        print(f"⚠️ Gemini ошибка: {e}")
        return None


async def _classify_with_groq(message_text: str, chat_id: int) -> dict:
    """Классификация через Groq (только текст, как fallback)."""
    knowledge = await get_channel_knowledge(chat_id)

    prompt = f"""
Ты — ИИ-модератор чата "Шабашка DNR" (Донецк, Макеевка). Классифицируй сообщение.

База знаний о канале (актуальная тематика и правила):
{knowledge}

КАТЕГОРИИ:
- SERVICE: человек предлагает свои услуги (мастер, ремонт, ногти, перевозки и т.д.).
- SEARCH: человек ищет мастера или работника.
- COMMERCIAL: реклама, ссылки на внешние ресурсы, слова "продам", "куплю", "сдам", "аренда", ссылки на другие каналы/сайты/паблики/группы. Это платные объявления, их нужно блокировать.
- OTHER: прочее (болтовня, вопросы, спам не по теме).

ВАЖНО:
- Любые ссылки (t.me, http, www, @username) = COMMERCIAL.
- Слова про продажу/покупку/аренду = COMMERCIAL (это не услуга, а торговля).
- Услуги мастеров = SERVICE.

Сообщение: "{message_text}"

Ответь СТРОГО в JSON-формате:
{{"category": "SERVICE|SEARCH|COMMERCIAL|OTHER", "reason": "краткое объяснение"}}
    """
    try:
        response = groq_client.chat.completions.create(
            model="llama-3.3-70b-versatile",
            messages=[
                {"role": "system", "content": "Ты — модератор. Отвечай только валидным JSON."},
                {"role": "user", "content": prompt}
            ],
            temperature=0.2,
            response_format={"type": "json_object"}
        )
        result = json.loads(response.choices[0].message.content)
        return {
            "category": result.get("category", "OTHER"),
            "reason": result.get("reason", "")
        }
    except Exception as e:
        print(f"❌ Ошибка классификации Groq: {e}")
        return {"category": "OTHER", "reason": f"Ошибка ИИ: {e}"}


async def classify_message(message_text: str, chat_id: int, bot=None, file_id: str = None) -> dict:
    """
    Классифицирует сообщение.

    Если есть фото (file_id + bot) — сначала пробует Gemini Vision.
    Если нет фото или Gemini недоступен — fallback на быстрые проверки + Groq.

    Возвращает: {"category": "SERVICE|SEARCH|COMMERCIAL|OTHER", "reason": "..."}
    """
    # Быстрая проверка: ссылки → сразу COMMERCIAL
    if message_text and URL_PATTERN.search(message_text):
        return {
            "category": "COMMERCIAL",
            "reason": f"Обнаружена ссылка: {URL_PATTERN.search(message_text).group(0)}"
        }

    # Быстрая проверка: коммерческие слова
    if message_text:
        lower_text = message_text.lower()
        for word in COMMERCIAL_KEYWORDS:
            if word in lower_text.split():
                return {
                    "category": "COMMERCIAL",
                    "reason": f"Обнаружено коммерческое слово: {word}"
                }

    # Если есть фото и бот — пробуем Gemini Vision
    print(f"🔍 classify_message: file_id={file_id is not None}, bot={bot is not None}, gemini_key={'YES' if GEMINI_API_KEY else 'NO'}")
    if file_id and bot and GEMINI_API_KEY:
        print(f"📥 Скачиваем фото для Gemini... file_id={file_id[:20]}...")
        img_bytes = await _download_file(file_id, bot)
        if img_bytes:
            print(f"✅ Фото скачано: {len(img_bytes)} байт, отправляем в Gemini")
            gemini_result = await _classify_with_gemini(message_text, [img_bytes], chat_id)
            if gemini_result:
                print(f"🤖 Gemini: {gemini_result['category']} | {gemini_result['reason']}")
                return gemini_result
        else:
            print(f"⚠️ Не удалось скачать фото")
    else:
        if not file_id:
            print(f"🔍 Нет file_id — используем Groq")
        elif not GEMINI_API_KEY:
            print(f"🔍 GEMINI_API_KEY пустой — используем Groq")

    # Fallback: Groq (только текст)
    if not message_text:
        message_text = "(фото без текста)"
    return await _classify_with_groq(message_text, chat_id)


async def classify_album(combined_text: str, messages: list, chat_id: int, bot) -> dict:
    """
    Классифицирует альбом — скачивает первое фото и отправляет в Gemini.
    Если Gemini недоступен — fallback на Groq по тексту.
    """
    # Быстрая проверка: ссылки → сразу COMMERCIAL
    if combined_text and URL_PATTERN.search(combined_text):
        return {
            "category": "COMMERCIAL",
            "reason": f"Обнаружена ссылка: {URL_PATTERN.search(combined_text).group(0)}"
        }

    # Быстрая проверка: коммерческие слова
    if combined_text:
        lower_text = combined_text.lower()
        for word in COMMERCIAL_KEYWORDS:
            if word in lower_text.split():
                return {
                    "category": "COMMERCIAL",
                    "reason": f"Обнаружено коммерческое слово: {word}"
                }

    # Пробуем Gemini Vision — берём до 3 фото из альбома
    if GEMINI_API_KEY and bot:
        images = []
        for msg in messages:
            photo = getattr(msg, 'photo', None)
            if photo:
                fid = photo[-1].file_id
                img = await _download_file(fid, bot)
                if img:
                    images.append(img)
                if len(images) >= 3:
                    break

        if images:
            gemini_result = await _classify_with_gemini(combined_text, images, chat_id)
            if gemini_result:
                print(f"🤖 Gemini (альбом): {gemini_result['category']} | {gemini_result['reason']}")
                return gemini_result

    # Fallback: Groq по тексту
    text = combined_text or "(фото без текста)"
    return await _classify_with_groq(text, chat_id)
