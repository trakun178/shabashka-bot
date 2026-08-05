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
GEMINI_API_KEY = os.getenv('GEMINI_API_KEY', '')
ZHIPU_API_KEY = os.getenv('ZHIPU_API_KEY', '')
QWEN_API_KEY = os.getenv('QWEN_API_KEY', '')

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
        pass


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
- SERVICE: человек предлагает свои услуги (мастер, ремонт, ногти, перевозки, уборка и т.д.). Если на фото или в тексте есть прайс-лист на УСЛУГИ, цены, номера телефонов для заказа услуги = SERVICE.
- SEARCH: человек ищет мастера или работника.
- COMMERCIAL: всё остальное. Сторонняя реклама, спам, реклама других Telegram-каналов, продажа ТОВАРОВ (продам квартиру, машину, телефон), ссылки, болтовня, мемы, непонятные тексты.

ВАЖНО:
- Любые услуги (даже с указанием цен и контактов) = SERVICE.
- Если на фото видны выполненные работы (ремонт, строительство, маникюр и т.д.) = SERVICE.
- Если на фото рекламный баннер сторонней компании, логотип, прайс на ТОВАРЫ, мемы, просто картинки = COMMERCIAL.
- Фото инструментов, рабочих процессов, грузовиков для перевозок = SERVICE.

Сообщение: "{message_text or '(фото без текста)'}"

Ответь СТРОГО в JSON-формате:
{{"category": "SERVICE|SEARCH|COMMERCIAL", "reason": "краткое объяснение"}}"""


def _parse_json_response(text: str) -> dict | None:
    """Извлекает JSON из ответа модели."""
    text = text.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[1] if "\n" in text else text[3:]
        if text.endswith("```"):
            text = text[:-3]
        text = text.strip()
    try:
        parsed = json.loads(text)
        category = parsed.get("category", "COMMERCIAL")
        # Защита: если ИИ ошибся и выдал OTHER или что-то иное, меняем на COMMERCIAL
        if category not in ["SERVICE", "SEARCH", "COMMERCIAL"]:
            category = "COMMERCIAL"
        return {
            "category": category,
            "reason": parsed.get("reason", "")
        }
    except json.JSONDecodeError:
        return None


# ============================================================
# 1) Qwen Vision (DashScope) - ОСНОВНОЙ ДЛЯ ФОТО
# ============================================================

async def _classify_with_qwen(message_text: str, images: list[bytes], chat_id: int, bot=None) -> dict | None:
    """Классификация фото через Qwen-VL (Alibaba DashScope)."""
    if not QWEN_API_KEY:
        return None

    knowledge = await get_channel_knowledge(chat_id)
    prompt = _build_vision_prompt(knowledge, message_text)

    # Формируем контент
    content = [{"type": "text", "text": prompt}]
    for img_bytes in images:
        b64 = base64.b64encode(img_bytes).decode('utf-8')
        content.append({
            "type": "image_url",
            "image_url": {
                "url": f"data:image/jpeg;base64,{b64}"
            }
        })

    headers = {
        "Authorization": f"Bearer {QWEN_API_KEY}",
        "Content-Type": "application/json"
    }
    
    models_to_try = ["Qwen3.7-Plus", "qwen-vl-plus", "qwen-vl-max"]
    
    # Пробуем китайский сервер, а при ошибке 401 - международный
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

            try:
                print(f"🔍 Qwen Vision попытка (модель: {model_name}, url: {url.split('//')[1][:15]}...)...")
                async with httpx.AsyncClient(timeout=30) as client:
                    resp = await client.post(url, json=payload, headers=headers)
                    
                    if resp.status_code == 401:
                        print(f"⚠️ Ошибка авторизации (401). Возможно, неверный регион сервера.")
                        break # Прерываем цикл моделей и пробуем следующий URL
                    
                    if resp.status_code != 200:
                        error_text = resp.text
                        print(f"⚠️ Модель {model_name} не подошла (HTTP {resp.status_code}): {error_text[:150]}")
                        continue
                        
                    data = resp.json()
                    text = data["choices"][0]["message"]["content"]
                    print(f"📩 Qwen ответил (модель {model_name}): {text[:100]}")
                    
                    result = _parse_json_response(text)
                    if result:
                        return result
                    return None
                    
            except Exception as e:
                print(f"❌ Qwen Vision ошибка ({model_name}): {e}")
                continue

    print("❌ Ни один сервер/модель Qwen не смогла обработать фото. Включаю фолбэк к Zhipu.")
    return None


# ============================================================
# 2) Zhipu AI - ФОЛБЭК 1
# ============================================================

async def _classify_with_zhipu(message_text: str, images: list[bytes], chat_id: int, bot=None) -> dict | None:
    """Классификация фото через Zhipu AI."""
    if not ZHIPU_API_KEY:
        return None

    knowledge = await get_channel_knowledge(chat_id)
    prompt = _build_vision_prompt(knowledge, message_text)

    # Формируем контент в формате OpenAI
    content = [{"type": "text", "text": prompt}]
    for img_bytes in images:
        b64 = base64.b64encode(img_bytes).decode('utf-8')
        content.append({
            "type": "image_url",
            "image_url": {
                "url": f"data:image/jpeg;base64,{b64}"
            }
        })

    url = "https://api.z.ai/api/paas/v4/chat/completions"
    headers = {
        "Authorization": f"Bearer {ZHIPU_API_KEY}",
        "Content-Type": "application/json"
    }
    
    # Пробуем модели из вашего списка
    vision_models = [
        "glm-4.5-air", 
        "glm-5", 
        "glm-4.7", 
        "glm-5.2", 
        "glm-5.1", 
        "glm-4.7-flash", 
        "glm-5-turbo"
    ]
    
    for model_name in vision_models:
        payload = {
            "model": model_name,
            "messages": [{"role": "user", "content": content}],
            "temperature": 0.2,
            "max_tokens": 200
        }

        try:
            print(f"🔍 Zhipu AI попытка (модель: {model_name})...")
            async with httpx.AsyncClient(timeout=30) as client:
                resp = await client.post(url, json=payload, headers=headers)
                
                if resp.status_code == 429:
                    print("⚠️ Zhipu AI: Слишком много запросов (429)")
                    return None
                    
                if resp.status_code != 200:
                    print(f"⚠️ Модель {model_name} не подошла (HTTP {resp.status_code}). Пробую следующую...")
                    continue
                    
                data = resp.json()
                text = data["choices"][0]["message"]["content"]
                print(f"📩 Zhipu ответил (модель {model_name}): {text[:100]}")
                
                result = _parse_json_response(text)
                if result:
                    return result
                return None
                
        except Exception as e:
            print(f"❌ Zhipu AI ошибка ({model_name}): {e}")
            continue

    print("❌ Ни одна модель Zhipu не смогла обработать фото. Включаю фолбэк к Gemini.")
    return None


# ============================================================
# 3) Gemini Vision - ФОЛБЭК 2
# ============================================================

async def _classify_with_gemini(message_text: str, images: list[bytes], chat_id: int, bot=None) -> dict | None:
    """Классификация через Gemini Flash Vision (REST API, httpx)."""
    if not GEMINI_API_KEY:
        return None

    knowledge = await get_channel_knowledge(chat_id)
    prompt = _build_vision_prompt(knowledge, message_text)

    # Строим parts для Gemini API
    parts = []
    for img_bytes in images:
        b64 = base64.b64encode(img_bytes).decode('utf-8')
        parts.append({
            "inline_data": {
                "mime_type": "image/jpeg",
                "data": b64
            }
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
            print(f"🔍 Gemini Vision попытка {attempt} (фото {len(images)} шт, ~{sum(len(i) for i in images)} байт)...")
            async with httpx.AsyncClient(timeout=30) as client:
                resp = await client.post(url, json=payload)
                if resp.status_code == 429:
                    print(f"⚠️ Gemini 429, ждём {delay}с...")
                    await asyncio.sleep(delay)
                    continue
                resp.raise_for_status()
                data = resp.json()
                text = data["candidates"][0]["content"]["parts"][0]["text"]
                print(f"📩 Gemini ответил: {text[:100]}")
                result = _parse_json_response(text)
                if result:
                    return result
                return None
        except httpx.HTTPStatusError as e:
            print(f"❌ Gemini HTTP {e.response.status_code}: {e.response.text[:200]}")
            if e.response.status_code == 429:
                await asyncio.sleep(delay)
                continue
            await _notify_admin(bot, f"\u26a0\ufe0f <b>Gemini Vision HTTP {e.response.status_code}</b>")
            return None
        except Exception as e:
            print(f"❌ Gemini Vision ошибка: {e}")
            return None

    print(f"❌ Gemini исчерпал 3 попытки")
    return None


# ============================================================
# 4) Groq Text (финальный фолбэк, без фото)
# ============================================================

async def _classify_with_groq_text(message_text: str, chat_id: int, bot=None) -> dict:
    """Классификация через Groq (только текст, финальный fallback)."""
    knowledge = await get_channel_knowledge(chat_id)

    prompt = f"""
Ты — ИИ-модератор чата "Шабашка DNR" (Донецк, Макеевка). Классифицируй сообщение.

База знаний о канале:
{knowledge}

КАТЕГОРИИ:
- SERVICE: человек предлагает свои услуги (мастер, ремонт, ногти, перевозки и т.д.). Даже если он пишет цены и номер телефона — это SERVICE.
- SEARCH: человек ищет мастера или работника.
- COMMERCIAL: всё остальное. Сторонняя реклама, спам, реклама других каналов, продажа ТОВАРОВ (продам квартиру, машину). Платные объявления о продаже, болтовня, мемы = COMMERCIAL.

ВАЖНО:
- Любые ссылки (t.me, http, www, @username) = COMMERCIAL.
- Слова про продажу ТОВАРОВ (продам машину, куплю телефон) = COMMERCIAL.
- Услуги мастеров, перевозки, ремонт (даже с ценами) = SERVICE.
- Если текст "(фото без текста)" — это значит фото не удалось проанализировать. Поставь COMMERCIAL.

Сообщение: "{message_text}"

Ответь СТРОГО в JSON-формате:
{{"category": "SERVICE|SEARCH|COMMERCIAL", "reason": "краткое объяснение"}}
    """
    try:
        print(f"🔍 Groq Text (llama-3.3-70b)...")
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
        
        category = result.get("category", "COMMERCIAL")
        if category not in ["SERVICE", "SEARCH", "COMMERCIAL"]:
            category = "COMMERCIAL"
            
        print(f"📩 Groq Text: {category} | {result.get('reason', '')[:60]}")
        return {
            "category": category,
            "reason": result.get("reason", "")
        }
    except Exception as e:
        print(f"❌ Groq Text ошибка: {e}")
        return {"category": "COMMERCIAL", "reason": f"Ошибка ИИ: {e}"}


# ============================================================
# Главные функции классификации
# ============================================================

async def _classify_image(message_text: str, images: list[bytes], chat_id: int, bot=None) -> dict | None:
    """Классификация фото. Цепочка: Qwen -> Zhipu -> Gemini -> None"""
    
    # 1. Пробуем Qwen
    result = await _classify_with_qwen(message_text, images, chat_id, bot=bot)
    if result:
        print(f"🤖 Qwen Vision: {result['category']} | {result['reason']}")
        return result
        
    # 2. Пробуем Zhipu
    result = await _classify_with_zhipu(message_text, images, chat_id, bot=bot)
    if result:
        print(f"🤖 Zhipu Vision: {result['category']} | {result['reason']}")
        return result
        
    # 3. Пробуем Gemini
    result = await _classify_with_gemini(message_text, images, chat_id, bot=bot)
    if result:
        print(f"🤖 Gemini Vision: {result['category']} | {result['reason']}")
        return result
        
    return None


async def classify_message(message_text: str, chat_id: int, bot=None, file_id: str = None) -> dict:
    """
    Классификация сообщения.
    Если есть фото — Qwen -> Zhipu -> Gemini -> Groq Text.
    Если нет — быстрые проверки + Groq текст.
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

    # Если есть фото — пробуем Vision API
    if file_id and bot:
        print(f"📷 Есть фото (file_id={file_id[:20]}...), пробуем Vision API")
        img_bytes = await _download_file(file_id, bot)
        if img_bytes:
            compressed = _compress_image(img_bytes)
            result = await _classify_image(message_text, [compressed], chat_id, bot=bot)
            if result:
                return result
            print(f"⚠️ Vision API не ответил, используем текст")
        else:
            print(f"❌ Не удалось скачать фото, используем текст")
            await _notify_admin(bot, f"\u26a0\ufe0f <b>Не удалось скачать фото</b> — классификация по тексту")

    # Финальный fallback: Groq текст
    text = message_text or "(фото без текста)"
    return await _classify_with_groq_text(text, chat_id, bot=bot)


async def classify_album(combined_text: str, messages: list, chat_id: int, bot) -> dict:
    """
    Классификация альбома — 1 фото через vision.
    Qwen -> Zhipu -> Gemini -> текст.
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

    # Vision API — 1 фото из альбома
    if bot:
        for msg in messages:
            photo = getattr(msg, 'photo', None)
            if photo:
                fid = photo[-1].file_id
                print(f"📷 Альбом: пробуем Vision API для фото {fid[:20]}...")
                img_bytes = await _download_file(fid, bot)
                if img_bytes:
                    compressed = _compress_image(img_bytes)
                    result = await _classify_image(combined_text, [compressed], chat_id, bot=bot)
                    if result:
                        return result
                    print(f"⚠️ Vision API не ответил на альбом, используем текст")
                else:
                    print(f"❌ Не удалось скачать фото из альбома")
                break

    # Финальный fallback: текст
    text = combined_text or "(фото без текста)"
    return await _classify_with_groq_text(text, chat_id, bot=bot)