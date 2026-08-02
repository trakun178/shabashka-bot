import os
import re
import json
import base64
import asyncio
import io
from PIL import Image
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

# Кэш для файла_id → bytes (чтобы не скачивать дважды)
_file_cache = {}

MAX_IMAGE_SIZE = 512  # максимальная сторона фото в пикселях


async def _download_file(file_id: str, bot) -> bytes | None:
    """Скачивает файл из Telegram по file_id, с кэшированием."""
    if file_id in _file_cache:
        return _file_cache[file_id]
    try:
        file = await bot.get_file(file_id)
        if not file.file_path:
            return None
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
        print(f"⚠️ Не удалось скачать файл: {e}")
        return None


def _compress_image(img_bytes: bytes) -> bytes:
    """Сжимает фото: уменьшает до MAX_IMAGE_SIZE и конвертирует в JPEG."""
    try:
        img = Image.open(io.BytesIO(img_bytes))
        # Конвертируем в RGB (если PNG с альфа-каналом)
        if img.mode in ('RGBA', 'P', 'LA'):
            img = img.convert('RGB')
        # Ресайзим если больше MAX_IMAGE_SIZE
        if max(img.size) > MAX_IMAGE_SIZE:
            img.thumbnail((MAX_IMAGE_SIZE, MAX_IMAGE_SIZE), Image.LANCZOS)
        # Сжимаем в JPEG с качеством 70
        buf = io.BytesIO()
        img.save(buf, format='JPEG', quality=70)
        result = buf.getvalue()
        print(f"📸 Фото сжато: {len(img_bytes)} → {len(result)} байт")
        return result
    except Exception as e:
        print(f"⚠️ Ошибка сжатия фото: {e}")
        return img_bytes


async def _classify_with_gemini(message_text: str, images: list[bytes], chat_id: int) -> dict | None:
    """
    Классификация через Gemini 2.0 Flash (видит фото + текст).
    С повтором при 429 (rate limit), до 3 попыток.
    """
    if not GEMINI_API_KEY:
        return None

    knowledge = await get_channel_knowledge(chat_id)

    parts = []

    # Добавляем фото (уже сжатые)
    for img_bytes in images:
        b64 = base64.b64encode(img_bytes).decode('utf-8')
        parts.append({
            "inline_data": {
                "mime_type": "image/jpeg",
                "data": b64
            }
        })

    prompt = f"""Ты — ИИ-модератор чата "Шабашка DNR" (Донецк, Макеевка). Классифицируй сообщение.

База знаний о канале:
{knowledge}

КАТЕГОРИИ:
- SERVICE: человек предлагает свои услуги (мастер, ремонт, ногти, перевозки и т.д.). Фотографии выполненных работ, инструменты, результаты работы = SERVICE.
- SEARCH: человек ищет мастера или работника.
- COMMERCIAL: реклама, ссылки, слова "продам", "куплю", "сдам", "аренда". Прайс-листы без контекста, рекламные баннеры, логотипы = COMMERCIAL.
- OTHER: прочее (болтовня, мемы, спам).

ВАЖНО:
- Если на фото видны выполненные работы (ремонт, строительство, маникюр и т.д.) = SERVICE.
- Если на фото рекламный баннер, логотип, прайс без контекста = COMMERCIAL.
- Фото инструментов или рабочих процессов = SERVICE.

Сообщение: "{message_text or '(фото без текста)'}"

Ответь СТРОГО в JSON-формате:
{{"category": "SERVICE|SEARCH|COMMERCIAL|OTHER", "reason": "краткое объяснение"}}"""
    parts.append({"text": prompt})

    # До 3 попыток с паузой при 429
    for attempt in range(3):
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
                if resp.status_code == 429:
                    wait = (attempt + 1) * 5  # 5, 10, 15 сек
                    print(f"⚠️ Gemini rate limit, ждём {wait}с... (попытка {attempt + 1}/3)")
                    await asyncio.sleep(wait)
                    continue
                resp.raise_for_status()
                result = resp.json()
                text = result["candidates"][0]["content"]["parts"][0]["text"]
                parsed = json.loads(text)
                return {
                    "category": parsed.get("category", "OTHER"),
                    "reason": parsed.get("reason", "")
                }
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 429:
                wait = (attempt + 1) * 5
                print(f"⚠️ Gemini rate limit, ждём {wait}с... (попытка {attempt + 1}/3)")
                await asyncio.sleep(wait)
                continue
            print(f"⚠️ Gemini ошибка HTTP {e.response.status_code}: {e}")
            return None
        except Exception as e:
            print(f"⚠️ Gemini ошибка: {e}")
            return None

    print(f"❌ Gemini: 3 попытки исчерпаны (rate limit)")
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
    if file_id and bot and GEMINI_API_KEY:
        img_bytes = await _download_file(file_id, bot)
        if img_bytes:
            compressed = _compress_image(img_bytes)
            gemini_result = await _classify_with_gemini(message_text, [compressed], chat_id)
            if gemini_result:
                print(f"🤖 Gemini: {gemini_result['category']} | {gemini_result['reason']}")
                return gemini_result

    # Fallback: Groq (только текст)
    if not message_text:
        message_text = "(фото без текста)"
    return await _classify_with_groq(message_text, chat_id)


async def classify_album(combined_text: str, messages: list, chat_id: int, bot) -> dict:
    """
    Классифицирует альбом — берём только 1 фото (самое большое) для Gemini.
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

    # Пробуем Gemini Vision — берём только 1 фото (экономия rate limit)
    if GEMINI_API_KEY and bot:
        for msg in messages:
            photo = getattr(msg, 'photo', None)
            if photo:
                fid = photo[-1].file_id
                img_bytes = await _download_file(fid, bot)
                if img_bytes:
                    compressed = _compress_image(img_bytes)
                    gemini_result = await _classify_with_gemini(combined_text, [compressed], chat_id)
                    if gemini_result:
                        print(f"🤖 Gemini (альбом): {gemini_result['category']} | {gemini_result['reason']}")
                        return gemini_result
                break  # только первое фото

    # Fallback: Groq по тексту
    text = combined_text or "(фото без текста)"
    return await _classify_with_groq(text, chat_id)
