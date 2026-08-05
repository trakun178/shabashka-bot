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

# ============================================================
# ФИЛЬТР ССЫЛОК: все ссылки КРОМЕ @username = COMMERCIAL
# (Viber/WhatsApp/Telegram и @username — НЕ ссылки!)
# ============================================================
URL_PATTERN = re.compile(
    r'(https?://\S+|www\.\S+|t\.me/\S+|telegram\.me/\S+|tg://\S+)',
    re.IGNORECASE
)

# Голые домены (MAKE.COM, site.ru) — с белым списком TLD, без ложных срабатываний
DOMAIN_PATTERN = re.compile(
    r'\b[a-z0-9-]+\.(com|net|org|ru|ua|su|io|info|biz|tv|me|рф|сайт)\b',
    re.IGNORECASE
)

# ============================================================
# COMMERCIAL: финансы/схемы, продажа товаров, нетематические услуги
# ============================================================
COMMERCIAL_PHRASES = [
    "обналич", "обнал", "помогу заработать", "помогу с заработ",
    "дам денег", "дам в долг", "вывод денег",
    "легкие деньги", "лёгкие деньги", "без вложений",
    "пассивный доход", "удаленный заработок", "заработок в интернете"
]

COMMERCIAL_WORDS_PATTERN = re.compile(
    r'\b(продам|продажа|продаю|продадим|куплю|купить|купим|купит|'
    r'сдам|сдаю|сдаётся|сниму|аренда|арендую|'
    r'такси|юрист|юридич|программист|программирование|'
    r'кредит|займ|займы|инвести|крипт|научу|'
    r'реклама|рекламный|заработок|заработа)\b',
    re.IGNORECASE
)

# ============================================================
# SERVICE: свои услуги (тематика чата)
# ============================================================
SERVICE_KEYWORDS = [
    "услуг", "ремонт", "мастер", "бригада", "разнорабоч", "подработк",
    "грузоперевоз", "перевозк", "грузчик", "монтаж", "демонтаж", "уборка",
    "сантехник", "электрик", "штукатур", "плиточник", "сварщик", "кровл",
    "фасад", "бетон", "кладк", "стяжк", "шпаклев", "поклейк", "натяжн",
    "бурени", "вывоз", "копка", "колю", "распиловк", "спил", "обрезк",
    "маникюр", "ногти", "парикмахер", "ресниц", "бров", "репетитор",
    "кладу", "делаю", "выполняю", "предлагаю", "занимаюсь", "работаю"
]

SEARCH_KEYWORDS = ["ищу", "требуется", "нужен", "нужна", "найму", "ваканс"]

# Телефон для быстрой проверки услуг
PHONE_PATTERN = re.compile(r'(\+\d[\d\s\-\(\)]{6,17}\d|\b8[\d\s\-\(\)]{9,15}\d)')

_file_cache = {}
MAX_CACHE_SIZE = 1000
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
    """Скачивает файл из Telegram по file_id, с кэшированием и лимитом."""
    if file_id in _file_cache:
        print(f"📁 Файл из кэша: {file_id[:20]}...")
        return _file_cache[file_id]

    if len(_file_cache) > MAX_CACHE_SIZE:
        _file_cache.clear()
        print("🧹 Кэш файлов очищен (превышен лимит)")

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
- SERVICE: человек ПРЕДОСТАВЛЯЕТ физические/бытовые услуги из тематики чата (ремонт, строительство, перевозки, уборка, ногти, распил, вывоз и т.д.).
- SEARCH: человек ИЩЕТ мастера или работника.
- COMMERCIAL: всё остальное.

КРИТИЧЕСКИ ВАЖНО (= COMMERCIAL):
- Такси, юрист, программист, сайты, реклама.
- Финансы: обналичка, "помогу заработать", "дам денег", кредиты, займы, инвестиции, крипта, "научу зарабатывать".
- Продажа/покупка ТОВАРОВ (продам машину, куплю телефон), аренда жилья.
- Ссылки (http, www, t.me), реклама других каналов, мемы, болтовня.

КРИТИЧЕСКИ ВАЖНО (= SERVICE):
- Предложение своих услуг/работ, даже с ценами, телефонами, Viber/WhatsApp/Telegram, @контактом.
- На фото видны выполненные работы, инструменты, прайс на УСЛУГИ = SERVICE.

Сообщение: "{message_text or '(фото без текста)'}"

Ответь СТРОГО в JSON-формате:
{{"category": "SERVICE|SEARCH|COMMERCIAL", "reason": "краткое объяснение"}}"""


def _parse_json_response(text: str) -> dict | None:
    """Извлекает JSON из ответа модели (умеет убирать ```json ... ```)."""
    if not text:
        return None
    text = text.strip()
    if text.startswith("```"):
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
        if category not in ["SERVICE", "SEARCH", "COMMERCIAL"]:
            category = "COMMERCIAL"
        return {
            "category": category,
            "reason": parsed.get("reason", "")
        }
    except json.JSONDecodeError:
        return None


def _check_links(text: str) -> dict | None:
    """Все ссылки КРОМЕ @username = COMMERCIAL."""
    if not text:
        return None
    m = URL_PATTERN.search(text) or DOMAIN_PATTERN.search(text)
    if m:
        return {
            "category": "COMMERCIAL",
            "reason": f"Обнаружена ссылка: {m.group(0)} (@username разрешены)"
        }
    return None


def _check_commercial(text: str) -> dict | None:
    """Финансовые схемы, продажа товаров, нетематические услуги = COMMERCIAL."""
    if not text:
        return None
    lower = text.lower()
    for ph in COMMERCIAL_PHRASES:
        if ph in lower:
            return {
                "category": "COMMERCIAL",
                "reason": f"Коммерческая фраза: {ph}"
            }
    m = COMMERCIAL_WORDS_PATTERN.search(text)
    if m:
        return {
            "category": "COMMERCIAL",
            "reason": f"Коммерческое слово: {m.group(0)}"
        }
    return None


def _quick_service_check(text: str) -> dict | None:
    """Свои услуги + телефон = SERVICE (без ИИ)."""
    if not text:
        return None
    lower = text.lower()
    if not PHONE_PATTERN.search(text):
        return None
    if any(kw in lower for kw in SEARCH_KEYWORDS):
        return None
    for kw in SERVICE_KEYWORDS:
        if kw in lower:
            return {
                "category": "SERVICE",
                "reason": f"Быстрая проверка: услуги с контактом (слово: {kw})"
            }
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

    # ✅ Убрана несуществующая модель Qwen3.7-Plus
    models_to_try = ["qwen-vl-plus", "qwen-vl-max"]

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
                        print("⚠️ Ошибка авторизации (401). Пробую другой URL.")
                        break  # к следующему URL

                    if resp.status_code == 429:
                        print("⚠️ Qwen 429, пробую следующую модель...")
                        continue

                    if resp.status_code != 200:
                        print(f"⚠️ {model_name} HTTP {resp.status_code}: {resp.text[:150]}")
                        continue

                    data = resp.json()
                    text = data["choices"][0]["message"]["content"]
                    print(f"📩 Qwen ответил ({model_name}): {text[:100]}")

                    result = _parse_json_response(text)
                    if result:
                        return result
                    # ✅ ИСПРАВЛЕНО: continue вместо return None (фолбэк работает)
                    print("⚠️ Qwen вернул невалидный JSON, пробую дальше")
                    continue
            except Exception as e:
                print(f"❌ Qwen Vision ошибка ({model_name}): {e}")
                continue

    print("❌ Qwen не справился. Фолбэк к Zhipu.")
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

    content = [{"type": "text", "text": prompt}]
    for img_bytes in images:
        b64 = base64.b64encode(img_bytes).decode('utf-8')
        content.append({
            "type": "image_url",
            "image_url": {"url": f"data:image/jpeg;base64,{b64}"}
        })

    url = "https://api.z.ai/api/paas/v4/chat/completions"
    headers = {
        "Authorization": f"Bearer {ZHIPU_API_KEY}",
        "Content-Type": "application/json"
    }

    vision_models = [
        "glm-4v-flash",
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
                    print(f"⚠️ {model_name} HTTP {resp.status_code}. Пробую следующую...")
                    continue

                data = resp.json()
                text = data["choices"][0]["message"]["content"]
                print(f"📩 Zhipu ответил ({model_name}): {text[:100]}")

                result = _parse_json_response(text)
                if result:
                    return result
                # ✅ ИСПРАВЛЕНО: continue вместо return None
                print("⚠️ Zhipu вернул невалидный JSON, пробую дальше")
                continue
        except Exception as e:
            print(f"❌ Zhipu AI ошибка ({model_name}): {e}")
            continue

    print("❌ Zhipu не справился. Фолбэк к Gemini.")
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
            print(f"🔍 Gemini Vision попытка {attempt} (фото {len(images)} шт)...")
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
                print("⚠️ Gemini вернул невалидный JSON")
                return None
        except httpx.HTTPStatusError as e:
            print(f"❌ Gemini HTTP {e.response.status_code}: {e.response.text[:200]}")
            if e.response.status_code == 429:
                await asyncio.sleep(delay)
                continue
            await _notify_admin(bot, f"⚠️ <b>Gemini Vision HTTP {e.response.status_code}</b>")
            return None
        except Exception as e:
            print(f"❌ Gemini Vision ошибка: {e}")
            return None

    print("❌ Gemini исчерпал 3 попытки")
    return None


# ============================================================
# 4) Groq Text (финальный фолбэк)
# ============================================================

async def _classify_with_groq_text(message_text: str, chat_id: int, bot=None) -> dict:
    """Классификация через Groq (только текст, финальный fallback)."""
    knowledge = await get_channel_knowledge(chat_id)

    prompt = f"""Ты — ИИ-модератор чата "Шабашка DNR" (Донецк, Макеевка). Классифицируй сообщение.

База знаний о канале:
{knowledge}

КАТЕГОРИИ:
- SERVICE: предлагает физические/бытовые услуги из тематики чата (ремонт, строительство, перевозки, уборка и т.д.).
- SEARCH: ищет мастера или работника.
- COMMERCIAL: всё остальное.

КРИТИЧЕСКИ ВАЖНО (= COMMERCIAL):
- Такси, юрист, программист, сайты, реклама.
- Обналичка, "помогу заработать", "дам денег", кредиты, займы, крипта, "научу зарабатывать".
- Продажа/покупка ТОВАРОВ, аренда жилья.
- Ссылки, реклама других каналов, мемы, болтовня.

КРИТИЧЕСКИ ВАЖНО (= SERVICE):
- Свои услуги, даже с ценами, телефонами, Viber/WhatsApp/Telegram, @контактом.

Сообщение: "{message_text}"

Ответь СТРОГО в JSON-формате:
{{"category": "SERVICE|SEARCH|COMMERCIAL", "reason": "краткое объяснение"}}"""

    try:
        print("🔍 Groq Text (llama-3.3-70b)...")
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
            print(f"📩 Groq Text: {result['category']} | {result['reason'][:60]}")
            return result
        print(f"⚠️ Groq вернул невалидный JSON: {raw_text[:100]}")
        return {"category": "COMMERCIAL", "reason": "Невалидный ответ ИИ"}
    except Exception as e:
        print(f"❌ Groq Text ошибка: {e}")
        return {"category": "COMMERCIAL", "reason": f"Ошибка ИИ: {e}"}


# ============================================================
# 5) ИИ-проверка дубликатов (семантическая)
# ============================================================

async def is_duplicate_by_ai(new_text: str, old_texts: list) -> tuple:
    """Сравнивает новое объявление со старыми по СМЫСЛУ, а не по точному тексту."""
    if not new_text or not old_texts:
        return (False, "")

    old_list = "\n".join(f"{i+1}. {t}" for i, t in enumerate(old_texts[:10]))
    prompt = f"""Ты — модератор доски объявлений. Определи, является ли НОВОЕ объявление дубликатом любого из СТАРЫХ.

Правила:
- Тот же смысл с добавленным/убранным телефоном, именем, мелкими правками = ДУБЛИКАТ.
- Повторная публикация той же услуги/запроса = ДУБЛИКАТ.
- Совершенно другая услуга или запрос = НЕ дубликат.

СТАРЫЕ объявления:
{old_list}

НОВОЕ объявление: "{new_text}"

Ответь СТРОГО в JSON-формате:
{{"is_dup": true, "reason": "кратко"}} или {{"is_dup": false, "reason": "кратко"}}"""

    try:
        print("🧠 ИИ-проверка дубликата (Groq)...")
        response = await asyncio.to_thread(
            groq_client.chat.completions.create,
            model="llama-3.3-70b-versatile",
            messages=[{"role": "user", "content": prompt}],
            temperature=0.1,
            response_format={"type": "json_object"}
        )
        data = json.loads(response.choices[0].message.content)
        is_dup = bool(data.get("is_dup", False))
        reason = data.get("reason", "")
        print(f"🧠 ИИ-дубль: {is_dup} | {reason[:60]}")
        return (is_dup, reason)
    except Exception as e:
        print(f"❌ Ошибка ИИ-проверки дубля: {e}")
        return (False, "")


# ============================================================
# Главные функции классификации
# ============================================================

async def _classify_image(message_text: str, images: list[bytes], chat_id: int, bot=None) -> dict | None:
    """Классификация фото. Цепочка: Qwen -> Zhipu -> Gemini -> None"""
    result = await _classify_with_qwen(message_text, images, chat_id, bot=bot)
    if result:
        print(f"🤖 Qwen Vision: {result['category']} | {result['reason']}")
        return result

    result = await _classify_with_zhipu(message_text, images, chat_id, bot=bot)
    if result:
        print(f"🤖 Zhipu Vision: {result['category']} | {result['reason']}")
        return result

    result = await _classify_with_gemini(message_text, images, chat_id, bot=bot)
    if result:
        print(f"🤖 Gemini Vision: {result['category']} | {result['reason']}")
        return result

    await _notify_admin(bot, "⚠️ <b>Все Vision API упали!</b> Qwen, Zhipu, Gemini не ответили.")
    return None


async def classify_message(message_text: str, chat_id: int, bot=None, file_id: str = None) -> dict:
    """
    Порядок проверок:
    1. Ссылки (кроме @username) → COMMERCIAL
    2. Коммерческие фразы/слова → COMMERCIAL
    3. Свои услуги + телефон → SERVICE
    4. Vision API → Groq текст
    """
    # 1. ЖЁСТКАЯ ПРОВЕРКА: ссылки (кроме @username) = COMMERCIAL
    links = _check_links(message_text)
    if links:
        print(f"🔗 {links['reason']}")
        return links

    # 2. ЖЁСТКАЯ ПРОВЕРКА: коммерция/финансы/нетематика = COMMERCIAL
    commercial = _check_commercial(message_text)
    if commercial:
        print(f"💰 {commercial['reason']}")
        return commercial

    # 3. БЫСТРАЯ ПРОВЕРКА: свои услуги + телефон = SERVICE
    quick = _quick_service_check(message_text)
    if quick:
        print(f"⚡ {quick['reason']}")
        return quick

    # 4. Если есть фото — пробуем Vision API
    if file_id and bot:
        print(f"📷 Есть фото (file_id={file_id[:20]}...), пробуем Vision API")
        img_bytes = await _download_file(file_id, bot)
        if img_bytes:
            compressed = _compress_image(img_bytes)
            result = await _classify_image(message_text, [compressed], chat_id, bot=bot)
            if result:
                return result
            print("⚠️ Vision API не ответил, используем текст")
        else:
            print("❌ Не удалось скачать фото, используем текст")
            await _notify_admin(bot, "⚠️ <b>Не удалось скачать фото</b> — классификация по тексту")

    # 5. Финальный fallback: Groq текст
    text = message_text or "(фото без текста)"
    return await _classify_with_groq_text(text, chat_id, bot=bot)


async def classify_album(combined_text: str, messages: list, chat_id: int, bot) -> dict:
    """Классификация альбома: те же проверки + 1 фото через vision."""
    # 1. Ссылки (кроме @username) = COMMERCIAL
    links = _check_links(combined_text)
    if links:
        print(f"🔗 (альбом) {links['reason']}")
        return links

    # 2. Коммерция = COMMERCIAL
    commercial = _check_commercial(combined_text)
    if commercial:
        print(f"💰 (альбом) {commercial['reason']}")
        return commercial

    # 3. Свои услуги + телефон = SERVICE
    quick = _quick_service_check(combined_text)
    if quick:
        print(f"⚡ (альбом) {quick['reason']}")
        return quick

    # 4. Vision API — 1 фото из альбома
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
                    print("⚠️ Vision API не ответил на альбом, используем текст")
                else:
                    print("❌ Не удалось скачать фото из альбома")
                break

    # 5. Финальный fallback: текст
    text = combined_text or "(фото без текста)"
    return await _classify_with_groq_text(text, chat_id, bot=bot)