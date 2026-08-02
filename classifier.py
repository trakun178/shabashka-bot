import os
import re
import json
import base64
import io
import asyncio
import httpx
from PIL import Image
from groq import Groq
from knowledge import get_channel_knowledge

groq_client = Groq(api_key=os.getenv("GROQ_API_KEY"))
ADMIN_ID = int(os.getenv('ADMIN_USER_ID') or '0')

# Регулярка для поиска ссылок
URL_PATTERN = re.compile(
    r'(https?://\S+|www\.\S+|t\.me/\S+|tg://\S+|@\w{4,}|[a-zA-Z0-9-]+\.[a-zA-Z]{2,}\S*)',
    re.IGNORECASE
)

# Ключевые слова коммерции
COMMERCIAL_KEYWORDS = ["продам", "куплю", "сдам", "сдаю", "аренда", "сниму", "продажа", "купить", "продать"]

# Кэш для файла_id → bytes
_file_cache = {}

MAX_IMAGE_SIZE = 512


async def _notify_admin(bot, text: str):
    """Отправляет уведомление админу в Telegram."""
    if not bot or not ADMIN_ID:
        return
    try:
        await bot.send_message(chat_id=ADMIN_ID, text=text, parse_mode="HTML")
    except Exception:
        pass  # не ломаемся если не удалось отправить


async def _download_file(file_id: str, bot) -> bytes | None:
    """Скачивает файл из Telegram по file_id, с кэшированием."""
    if file_id in _file_cache:
        print(f"📁 Файл из кэша: {file_id[:20]}...")
        return _file_cache[file_id]
    try:
        print(f"📥 Скачиваю файл {file_id[:20]}...")
        file = await bot.get_file(file_id)
        if not file.file_path:
            print(f"⚠️ Нет file_path для {file_id[:20]}")
            return None
        url = file.file_path
        if not url.startswith('http'):
            url = f"https://api.telegram.org/file/bot{os.getenv('BOT_TOKEN')}/{url}"
        async with httpx.AsyncClient(timeout=20) as client:
            resp = await client.get(url)
            resp.raise_for_status()
            data = resp.content
            _file_cache[file_id] = data
            print(f"✅ Скачано: {len(data)} байт")
            return data
    except Exception as e:
        print(f"❌ Ошибка скачивания файла: {e}")
        return None


def _compress_image(img_bytes: bytes) -> bytes:
    """Сжимает фото до 512px, JPEG 70%."""
    try:
        img = Image.open(io.BytesIO(img_bytes))
        if img.mode in ('RGBA', 'P', 'LA'):
            img = img.convert('RGB')
        if max(img.size) > MAX_IMAGE_SIZE:
            img.thumbnail((MAX_IMAGE_SIZE, MAX_IMAGE_SIZE), Image.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, format='JPEG', quality=70)
        result = buf.getvalue()
        print(f"📸 Фото сжато: {len(img_bytes)} → {len(result)} байт")
        return result
    except Exception as e:
        print(f"⚠️ Ошибка сжатия: {e}")
        return img_bytes


def _build_vision_prompt(knowledge: str, message_text: str) -> str:
    """Общий промпт для классификации (текст + фото)."""
    return f"""Ты — ИИ-модератор чата "Шабашка DNR" (Донецк, Макеевка). Классифицируй сообщение.

База знаний о канале:
{knowledge}

КАТЕГОРИИ:
- SERVICE: человек предлагает свои услуги (мастер, ремонт, ногти, перевозки и т.д.). Фотографии выполненных работ, инструменты, результаты = SERVICE.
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


async def _classify_with_groq_vision(message_text: str, images: list[bytes], chat_id: int, bot=None) -> dict | None:
    """Классификация через Groq Vision (llama-3.2-11b-vision)."""
    knowledge = await get_channel_knowledge(chat_id)
    prompt = _build_vision_prompt(knowledge, message_text)

    content = []
    for img_bytes in images:
        b64 = base64.b64encode(img_bytes).decode('utf-8')
        content.append({
            "type": "image_url",
            "image_url": {"url": f"data:image/jpeg;base64,{b64}"}
        })
    content.append({"type": "text", "text": prompt})

    try:
        print(f"🔍 Вызываю Groq Vision (фото {len(images)} шт, ~{sum(len(i) for i in images)} байт)...")
        # Запускаем sync-клиент Groq в отдельном потоке чтобы не блокировать event loop
        response = await asyncio.to_thread(
            groq_client.chat.completions.create,
            model="meta-llama/llama-4-scout-17b-16e-instruct",
            messages=[
                {"role": "system", "content": "Ты — модератор. Отвечай только валидным JSON."},
                {"role": "user", "content": content}
            ],
            temperature=0.2,
            max_tokens=200,
        )
        text = response.choices[0].message.content
        print(f"📩 Groq Vision ответил: {text[:100]}")
        # Извлекаем JSON из ответа (модель может обернуть в ```json ... ```)
        text = text.strip()
        if text.startswith("```"):
            text = text.split("\n", 1)[1] if "\n" in text else text[3:]
            if text.endswith("```"):
                text = text[:-3]
            text = text.strip()
        parsed = json.loads(text)
        return {
            "category": parsed.get("category", "OTHER"),
            "reason": parsed.get("reason", "")
        }
    except Exception as e:
        print(f"❌ Groq Vision ошибка: {e}")
        await _notify_admin(bot, f"\u26a0\ufe0f <b>Groq Vision ошибка:</b> {e}")
        return None


async def _classify_with_groq_text(message_text: str, chat_id: int, bot=None) -> dict:
    """Классификация через Groq (только текст, fallback)."""
    knowledge = await get_channel_knowledge(chat_id)

    prompt = f"""
Ты — ИИ-модератор чата "Шабашка DNR" (Донецк, Макеевка). Классифицируй сообщение.

База знаний о канале:
{knowledge}

КАТЕГОРИИ:
- SERVICE: человек предлагает свои услуги (мастер, ремонт, ногти, перевозки и т.д.).
- SEARCH: человек ищет мастера или работника.
- COMMERCIAL: реклама, ссылки, слова "продам", "куплю", "сдам", "аренда". Платные объявления = COMMERCIAL.
- OTHER: прочее (болтовня, вопросы, спам).

ВАЖНО:
- Любые ссылки (t.me, http, www, @username) = COMMERCIAL.
- Слова про продажу/покупку/аренду = COMMERCIAL.
- Услуги мастеров = SERVICE.
- Если текст "(фото без текста)" — это значит фото не удалось проанализировать. Поставь OTHER.

Сообщение: "{message_text}"

Ответь СТРОГО в JSON-формате:
{{"category": "SERVICE|SEARCH|COMMERCIAL|OTHER", "reason": "краткое объяснение"}}
    """
    try:
        print(f"🔍 Вызываю Groq Text (llama-3.3-70b)...")
        response = await asyncio.to_thread(
            groq_client.chat.completions.create,
            model="llama-3.3-70b-versatile",
            messages=[
                {"role": "system", "content": "Ты — модератор. Отвечай только валидным JSON."},
                {"role": "user", "content": prompt}
            ],
            temperature=0.2,
            response_format={"type": "json_object"}
        )
        result = json.loads(response.choices[0].message.content)
        print(f"📩 Groq Text ответил: {result.get('category')} | {result.get('reason', '')[:60]}")
        return {
            "category": result.get("category", "OTHER"),
            "reason": result.get("reason", "")
        }
    except Exception as e:
        print(f"❌ Ошибка классификации Groq Text: {e}")
        return {"category": "OTHER", "reason": f"Ошибка ИИ: {e}"}


async def classify_message(message_text: str, chat_id: int, bot=None, file_id: str = None) -> dict:
    """
    Классифицирует сообщение.
    Если есть фото — Groq Vision. Если нет — быстрые проверки + Groq текст.
    """
    # Быстрая проверка: ссылки → COMMERCIAL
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

    # Если есть фото — Groq Vision
    if file_id and bot:
        print(f"📷 Есть фото (file_id={file_id[:20]}...), пробуем Groq Vision")
        img_bytes = await _download_file(file_id, bot)
        if img_bytes:
            compressed = _compress_image(img_bytes)
            result = await _classify_with_groq_vision(message_text, [compressed], chat_id, bot=bot)
            if result:
                print(f"\U0001f916 Groq Vision: {result['category']} | {result['reason']}")
                return result
            print(f"⚠️ Groq Vision не ответил, используем текст")
        else:
            print(f"❌ Не удалось скачать фото, используем текст")
            await _notify_admin(bot, f"\u26a0\ufe0f <b>Не удалось скачать фото</b> (file_id={file_id[:15]}...) — классификация по тексту")

    # Fallback: Groq текст
    text = message_text or "(фото без текста)"
    return await _classify_with_groq_text(text, chat_id, bot=bot)


async def classify_album(combined_text: str, messages: list, chat_id: int, bot) -> dict:
    """
    Классифицирует альбом — 1 фото через Groq Vision.
    Fallback на текст если не получилось.
    """
    # Быстрая проверка: ссылки → COMMERCIAL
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

    # Groq Vision — 1 фото из альбома
    if bot:
        for msg in messages:
            photo = getattr(msg, 'photo', None)
            if photo:
                fid = photo[-1].file_id
                print(f"📷 Альбом: пробуем Groq Vision для фото {fid[:20]}...")
                img_bytes = await _download_file(fid, bot)
                if img_bytes:
                    compressed = _compress_image(img_bytes)
                    result = await _classify_with_groq_vision(combined_text, [compressed], chat_id, bot=bot)
                    if result:
                        print(f"\U0001f916 Groq Vision (альбом): {result['category']} | {result['reason']}")
                        return result
                    print(f"⚠️ Groq Vision не ответил на альбом, используем текст")
                else:
                    print(f"❌ Не удалось скачать фото из альбома")
                break

    # Fallback: текст
    text = combined_text or "(фото без текста)"
    return await _classify_with_groq_text(text, chat_id, bot=bot)
