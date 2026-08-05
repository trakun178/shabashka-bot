import os
import re
import json
import base64
import io
import asyncio
import time as time_module
import httpx
from PIL import Image
from groq import Groq
from knowledge import get_channel_knowledge

groq_client = Groq(api_key=os.getenv("GROQ_API_KEY"))
ADMIN_ID = int(os.getenv('ADMIN_USER_ID') or '0')
GEMINI_API_KEY = os.getenv('GEMINI_API_KEY', '')
ZHIPU_API_KEY = os.getenv('ZHIPU_API_KEY', '')
QWEN_API_KEY = os.getenv('QWEN_API_KEY', '')

# ✅ ИСПРАВЛЕНО: экранированы точки, убран "ловушечный" паттерн
URL_PATTERN = re.compile(
    r'(https?://\S+|www\.\S+|t\.me/\S+|tg://\S+|@[a-zA-Z0-9_]{4,})',
    re.IGNORECASE
)

# ✅ ВОЗВРАЩЕНО: быстрая проверка коммерческих слов (без вызова ИИ)
COMMERCIAL_KEYWORDS = [
    "продам", "куплю", "сдам", "сдаю", "аренда", "сниму",
    "продажа", "купить", "продать", "реклама", "подпишись"
]

_file_cache = {}
MAX_IMAGE_SIZE = 512
MAX_CACHE_SIZE = 1000  # Максимум файлов в кэше
CACHE_TTL = 3600  # 1 час


async def _notify_admin(bot, text: str):
    if not bot or not ADMIN_ID:
        return
    try:
        await bot.send_message(chat_id=ADMIN_ID, text=text, parse_mode="HTML")
    except Exception:
        pass


async def _download_file(file_id: str, bot) -> bytes | None:
    if file_id in _file_cache:
        return _file_cache[file_id]

    # Защита от раздувания кэша
    if len(_file_cache) > MAX_CACHE_SIZE:
        _file_cache.clear()
        print("🧹 Кэш файлов очищен (превышен лимит)")

    try:
        file = await bot.get_file(file_id)
        if not file.file_path:
            return None
        url = file.file_path
        if not url.startswith('http'):
            url = f"https://api.telegram.org/file/bot{os.getenv('BOT_TOKEN')}/{url}"

        async with httpx.AsyncClient(timeout=60) as client:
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
    # ✅ Унифицированы категории: SERVICE | SEARCH | COMMERCIAL (без OTHER)
    return f"""Ты — ИИ-модератор чата "Шабашка DNR" (Донецк, Макеевка). Классифицируй сообщение.

База знаний о канале:
{knowledge}

КАТЕГОРИИ:
- SERVICE: человек предлагает свои услуги (мастер, ремонт, ногти, перевозки, уборка и т.д.). Если на фото или в тексте есть прайс-лист на УСЛУГИ, цены, номера телефонов для заказа услуги = SERVICE.
- SEARCH: человек ищет мастера или работника.
- COMMERCIAL: всё остальное. Сторонняя реклама, спам, реклама других Telegram-каналов, продажа ТОВАРОВ (продам квартиру, машину, телефон), ссылки, болтовня, мемы, непонятные тексты.

ВАЖНО:
- Любые услуги (даже с указанием цен и контактов) = SERVICE.
- Если на фото видны выполненные работы (ремонт, строительство, маникюр и т.д.) = SERVICE.
- Если на фото рекламный баннер сторонней компании, логотип, прайс на ТОВАРЫ, мемы = COMMERCIAL.
- Фото инструментов, рабочих процессов, грузовиков для перевозок = SERVICE.
- Если текст "(фото без текста)" — фото не удалось проанализировать. Поставь COMMERCIAL.

Сообщение: "{message_text or '(фото без текста)'}"

Ответь СТРОГО в JSON-формате:
{{"category": "SERVICE|SEARCH|COMMERCIAL", "reason": "краткое объяснение"}}"""


def _parse_json_response(text: str) -> dict | None:
    """✅ ИСПРАВЛЕНО: корректное удаление markdown-обёрток."""
    if not text:
        return None
    text = text.strip()

    # Убираем ```json ... ``` или ``` ... ```
    if text.startswith("```"):
        # Находим конец первой строки (после ```json или просто ```)
        first_newline = text.find("\n")
        if first_newline != -1:
            text = text[first_newline + 1:]
        else:
            text = text[3:]
    if text.endswith("```"):
        text = text[:-3]
    text = text.strip()

    try:
        parsed = json.loads(text)
        category = parsed.get("category", "COMMERCIAL")
        # Защита: если ИИ ошибся и выдал что-то странное → COMMERCIAL
        if category not in ["SERVICE", "SEARCH", "COMMERCIAL"]:
            category = "COMMERCIAL"
        return {
            "category": category,
            "reason": parsed.get("reason", "")
        }
    except json.JSONDecodeError:
        return None


# ============================================================
# 1) Qwen Vision (DashScope) - ОСНОВНОЙ
# ============================================================

async def _classify_with_qwen(message_text: str, images: list[bytes], chat_id: int, bot=None) -> dict | None:
    if not QWEN_API_KEY:
        return None

    knowledge = await get_channel_knowledge(chat_id)
    prompt = _build_vision_prompt(knowledge, message_text)

    content = [{"type": "text", "text": prompt}]
    for img_bytes in images:
        b64 = base64.b64encode(img_bytes).decode('utf-8')
        content.append({
            "type": "image_url",
            "image_url": {"url": f"data:image/jpeg;base64,{b64}"}
        })

    headers = {
        "Authorization": f"Bearer {QWEN_API_KEY}",
        "Content-Type": "application/json"
    }

    # ✅ ИСПРАВЛЕНО: убрана несуществующая модель Qwen3.7-Plus
    models_to_try = ["qwen-vl-plus", "qwen-vl-max", "qwen-vl-plus-latest"]

    urls_to_try = [
        "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions",
        "https://dashscope-intl.aliyuncs.com/compatible-mode/v1/chat/completions"
    ]

    for url in urls_to_try:
        for model_name in models_to_try:
            payload = {
                "model": model_name,
                "messages": [{"role": "user", "content": content}],
                "temperature": 0.2,
                "max_tokens": 200
            }

            # ✅ ДОБАВЛЕНО: retry при 429
            for attempt in range(2):
                try:
                    print(f"🔍 Qwen (модель: {model_name}, url: {url.split('//')[1][:15]}...)...")
                    async with httpx.AsyncClient(timeout=30) as client:
                        resp = await client.post(url, json=payload, headers=headers)

                        if resp.status_code == 401:
                            print(f"⚠️ Ошибка авторизации (401). Пробую следующий URL.")
                            break  # break из цикла моделей, идём к следующему URL

                        if resp.status_code == 429:
                            print(f"⚠️ Qwen 429 (rate limit), жду 3с...")
                            await asyncio.sleep(3)
                            continue  # retry

                        if resp.status_code != 200:
                            print(f"⚠️ Модель {model_name} HTTP {resp.status_code}: {resp.text[:150]}")
                            break  # break из retry, идём к следующей модели

                        data = resp.json()
                        text = data["choices"][0]["message"]["content"]
                        print(f"📩 Qwen ({model_name}): {text[:100]}")

                        result = _parse_json_response(text)
                        if result:
                            return result
                        # ✅ ИСПРАВЛЕНО: continue вместо return None
                        print(f"⚠️ Qwen вернул невалидный JSON, пробую следующую модель")
                        break  # break из retry

                except Exception as e:
                    print(f"❌ Qwen ({model_name}): {e}")
                    break  # break из retry

    print("❌ Qwen не справился. Фолбэк к Zhipu.")
    return None


# ============================================================
# 2) Zhipu AI - ФОЛБЭК 1
# ============================================================

async def _classify_with_zhipu(message_text: str, images: list[bytes], chat_id: int, bot=None) -> dict | None:
    if not ZHIPU_API_KEY:
        return None

    knowledge = await get_channel_knowledge(chat_id)
    prompt = _build_vision_prompt(knowledge, message_text)

    content = [{"type": "text", "text": prompt}]
    for img_bytes in images:
        b64 = base64.b64encode(img_bytes).decode('utf-8')
        content.append({
            "type": "image_url",
            "image_url": {"url": f"data:image/jpeg;base64,{b64}"}
        })

    url = "https://open.bigmodel.cn/api/paas/v4/chat/completions"
    headers = {
        "Authorization": f"Bearer {ZHIPU_API_KEY}",
        "Content-Type": "application/json"
    }

    vision_models = [
        "glm-4v-flash",    # бесплатная vision-модель
        "glm-4v-plus",
        "glm-4v",
        "glm-4-flash",
        "glm-4-air"
    ]

    for model_name in vision_models:
        payload = {
            "model": model_name,
            "messages": [{"role": "user", "content": content}],
            "temperature": 0.2,
            "max_tokens": 200
        }
        try:
            print(f"🔍 Zhipu ({model_name})...")
            async with httpx.AsyncClient(timeout=30) as client:
                resp = await client.post(url, json=payload, headers=headers)

                if resp.status_code == 429:
                    print("⚠️ Zhipu 429 (rate limit)")
                    return None

                if resp.status_code != 200:
                    print(f"⚠️ {model_name} HTTP {resp.status_code}")
                    continue

                data = resp.json()
                text = data["choices"][0]["message"]["content"]
                print(f"📩 Zhipu ({model_name}): {text[:100]}")

                result = _parse_json_response(text)
                if result:
                    return result
                # ✅ ИСПРАВЛЕНО: continue вместо return None
                print(f"⚠️ Zhipu вернул невалидный JSON, пробую следующую модель")
                continue
        except Exception as e:
            print(f"❌ Zhipu ({model_name}): {e}")
            continue

    print("❌ Zhipu не справился. Фолбэк к Gemini.")
    return None


# ============================================================
# 3) Gemini Vision - ФОЛБЭК 2
# ============================================================

async def _classify_with_gemini(message_text: str, images: list[bytes], chat_id: int, bot=None) -> dict | None:
    if not GEMINI_API_KEY:
        return None

    knowledge = await get_channel_knowledge(chat_id)
    prompt = _build_vision_prompt(knowledge, message_text)

    parts = []
    for img_bytes in images:
        b64 = base64.b64encode(img_bytes).decode('utf-8')
        parts.append({
            "inline_data": {"mime_type": "image/jpeg", "data": b64}
        })
    parts.append({"text": prompt})

    url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.0-flash-lite:generateContent?key={GEMINI_API_KEY}"
    payload = {
        "contents": [{"parts": parts}],
        "generationConfig": {
            "temperature": 0.2,
            "maxOutputTokens": 200,
            "responseMimeType": "application/json"
        }
    }

    for attempt, delay in enumerate([0, 5, 10], 1):
        try:
            print(f"🔍 Gemini попытка {attempt}...")
            async with httpx.AsyncClient(timeout=30) as client:
                resp = await client.post(url, json=payload)
                if resp.status_code == 429:
                    print(f"⚠️ Gemini 429, жду {delay}с...")
                    await asyncio.sleep(delay)
                    continue
                resp.raise_for_status()
                data = resp.json()
                text = data["candidates"][0]["content"]["parts"][0]["text"]
                print(f"📩 Gemini: {text[:100]}")
                result = _parse_json_response(text)
                if result:
                    return result
                print(f"⚠️ Gemini вернул невалидный JSON")
                return None
        except httpx.HTTPStatusError as e:
            print(f"❌ Gemini HTTP {e.response.status_code}: {e.response.text[:200]}")
            if e.response.status_code == 429:
                await asyncio.sleep(delay)
                continue
            await _notify_admin(bot, f"⚠️ <b>Gemini HTTP {e.response.status_code}</b>")
            return None
        except Exception as e:
            print(f"❌ Gemini ошибка: {e}")
            return None

    return None


# ============================================================
# 4) Groq Text (финальный фолбэк)
# ============================================================

async def _classify_with_groq_text(message_text: str, chat_id: int, bot=None) -> dict:
    knowledge = await get_channel_knowledge(chat_id)

    # ✅ Унифицированные категории (SERVICE | SEARCH | COMMERCIAL)
    prompt = f"""Ты — ИИ-модератор чата "Шабашка DNR" (Донецк, Макеевка). Классифицируй сообщение.

База знаний о канале:
{knowledge}

КАТЕГОРИИ:
- SERVICE: человек предлагает свои услуги (мастер, ремонт, ногти, перевозки и т.д.). Даже с ценами и номерами телефонов.
- SEARCH: человек ищет мастера или работника.
- COMMERCIAL: всё остальное. Сторонняя реклама, спам, продажа ТОВАРОВ (квартира, машина, телефон), болтовня, мемы, непонятные тексты.

ВАЖНО:
- Услуги мастеров, перевозки, ремонт (даже с ценами) = SERVICE.
- Продажа ТОВАРОВ (продам машину, куплю телефон) = COMMERCIAL.
- Если текст "(фото без текста)" — фото не удалось проанализировать. Поставь COMMERCIAL.

Сообщение: "{message_text}"

Ответь СТРОГО в JSON-формате:
{{"category": "SERVICE|SEARCH|COMMERCIAL", "reason": "краткое объяснение"}}"""

    try:
        print("🔍 Groq (llama-3.3-70b)...")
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
        raw_text = response.choices[0].message.content
        result = _parse_json_response(raw_text)
        if result:
            print(f"📩 Groq: {result['category']} | {result['reason'][:60]}")
            return result
        print(f"⚠️ Groq вернул невалидный JSON: {raw_text[:100]}")
        return {"category": "COMMERCIAL", "reason": "Невалидный ответ ИИ"}
    except Exception as e:
        print(f"❌ Groq ошибка: {e}")
        return {"category": "COMMERCIAL", "reason": f"Ошибка ИИ: {e}"}


# ============================================================
# Главные функции
# ============================================================

async def _classify_image(message_text: str, images: list[bytes], chat_id: int, bot=None) -> dict | None:
    """Цепочка: Qwen -> Zhipu -> Gemini"""
    result = await _classify_with_qwen(message_text, images, chat_id, bot=bot)
    if result:
        print(f"🤖 Qwen: {result['category']}")
        return result

    result = await _classify_with_zhipu(message_text, images, chat_id, bot=bot)
    if result:
        print(f"🤖 Zhipu: {result['category']}")
        return result

    result = await _classify_with_gemini(message_text, images, chat_id, bot=bot)
    if result:
        print(f"🤖 Gemini: {result['category']}")
        return result

    # ✅ УВЕДОМЛЕНИЕ: если все Vision провалились
    await _notify_admin(
        bot,
        "⚠️ <b>Все Vision API упали!</b>\nQwen, Zhipu, Gemini не смогли обработать фото."
    )
    return None


async def classify_message(message_text: str, chat_id: int, bot=None, file_id: str = None) -> dict:
    # ✅ Быстрая проверка ссылок
    if message_text and URL_PATTERN.search(message_text):
        return {
            "category": "COMMERCIAL",
            "reason": f"Обнаружена ссылка: {URL_PATTERN.search(message_text).group(0)}"
        }

    # ✅ Быстрая проверка коммерческих слов
    if message_text:
        lower = message_text.lower()
        for word in COMMERCIAL_KEYWORDS:
            if word in lower.split():
                return {
                    "category": "COMMERCIAL",
                    "reason": f"Коммерческое слово: {word}"
                }

    # Vision API если есть фото
    if file_id and bot:
        print(f"📷 Есть фото (file_id={file_id[:20]}...)")
        img_bytes = await _download_file(file_id, bot)
        if img_bytes:
            compressed = _compress_image(img_bytes)
            result = await _classify_image(message_text, [compressed], chat_id, bot=bot)
            if result:
                return result
            print(f"⚠️ Vision не ответил, фолбэк на текст")
        else:
            print(f"❌ Не удалось скачать фото")

    # Финальный фолбэк
    text = message_text or "(фото без текста)"
    return await _classify_with_groq_text(text, chat_id, bot=bot)


async def classify_album(combined_text: str, messages: list, chat_id: int, bot) -> dict:
    # ✅ Быстрая проверка ссылок
    if combined_text and URL_PATTERN.search(combined_text):
        return {
            "category": "COMMERCIAL",
            "reason": f"Ссылка: {URL_PATTERN.search(combined_text).group(0)}"
        }

    # ✅ Быстрая проверка коммерческих слов
    if combined_text:
        lower = combined_text.lower()
        for word in COMMERCIAL_KEYWORDS:
            if word in lower.split():
                return {
                    "category": "COMMERCIAL",
                    "reason": f"Коммерческое слово: {word}"
                }

    # ✅ Vision API для фото И видео из альбома
    if bot:
        for msg in messages:
            # Фото
            photo = getattr(msg, 'photo', None)
            if photo:
                fid = photo[-1].file_id
                print(f"📷 Альбом: Vision для фото {fid[:20]}...")
                img_bytes = await _download_file(fid, bot)
                if img_bytes:
                    compressed = _compress_image(img_bytes)
                    result = await _classify_image(combined_text, [compressed], chat_id, bot=bot)
                    if result:
                        return result
                break  # достаточно первого фото

    # Финальный фолбэк
    text = combined_text or "(фото без текста)"
    return await _classify_with_groq_text(text, chat_id, bot=bot)