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
from supabase import create_client  # type: ignore[import-untyped]
from knowledge import get_channel_knowledge
from typing import Any

groq_client = Groq(api_key=os.getenv("GROQ_API_KEY"))
supabase = create_client(
    os.getenv("SUPABASE_URL") or "",
    os.getenv("SUPABASE_KEY") or ""
)

ADMIN_ID = int(os.getenv('ADMIN_USER_ID') or '0')
GEMINI_API_KEY = os.getenv('GEMINI_API_KEY', '')
ZHIPU_API_KEY = os.getenv('ZHIPU_API_KEY', '')
QWEN_API_KEY = os.getenv('QWEN_API_KEY', '')

# Pillow>=10 по requirements.txt — Resampling существует всегда
_RESAMPLE = Image.Resampling.LANCZOS

# ✅ Модели Groq с автоперебором (отключённые пропускаются)
GROQ_MODELS = [
    "meta-llama/llama-4-scout-17b-16e-instruct",
    "openai/gpt-oss-120b",
    "qwen/qwen3-32b",
    "llama-3.1-8b-instant",
    "llama-3.3-70b-versatile",
]

# ✅ Ссылки: всё КРОМЕ @username = COMMERCIAL
URL_PATTERN = re.compile(
    r'(https?://\S+|www\.\S+|t\.me/\S+|telegram\.me/\S+|tg://\S+)',
    re.IGNORECASE
)
DOMAIN_PATTERN = re.compile(
    r'\b[a-z0-9-]+\.(com|net|org|ru|ua|su|io|info|biz|tv|me|рф|сайт)\b',
    re.IGNORECASE
)

# ✅ Магазины / продажа товаров / финансовые схемы / топливо / реклама / ритуалка
COMMERCIAL_PHRASES = [
    "обналич", "обнал", "помогу заработать", "помогу с заработ",
    "дам денег", "дам в долг", "вывод денег",
    "легкие деньги", "лёгкие деньги", "без вложений",
    "пассивный доход", "удаленный заработок", "заработок в интернете",
    "большой выбор", "широкий ассортимент", "в наличии",
    "оптом и в розницу", "розница и опт", "наш магазин",
    "каталог", "прайс на товары", "доставка товара",
    "выкуп авто", "автовыкуп",
    # ТОПЛИВО / ПОСТАВКИ
    "поставки бензина", "поставки дизельного", "поставки топлива",
    "поставки нефтепродуктов", "бензин оптом", "дизтопливо оптом",
    "солярка оптом", "топливо оптом", "поставка бензина", "поставка топлива",
    # РЕКЛАМА / ПРОДВИЖЕНИЕ
    "сделаю рекламу", "реклама в соцсетях", "реклама в социальных сетях",
    "размещу рекламу", "распространю рекламу", "помогу с рекламой",
    "настрою рекламу", "таргетированная реклама", "продвижение в соцсетях",
    "продвижение в социальных", "сделаю продвижение", "продвижение товаров",
    "реклама вашего товара", "реклама вашего канала",
    # ПАССАЖИРСКИЕ / ПРОКАТ / РИТУАЛЬНЫЕ / БЬЮТИ
    "пассажирские перевозки", "перевозка людей", "подвезу людей",
    "авто напрокат", "аренда авто", "прокат авто",
    "ритуальные услуги", "наращивание ресниц", "коррекция бровей",
    "укладка волос", "выездной массаж", "торты на заказ",
]

COMMERCIAL_WORDS_PATTERN = re.compile(
    r'\b(продам|продаж|продаю|куплю|купит|купим|'
    r'сдам|сдаю|сдаётся|сниму|аренд|'
    r'такси|юрист|юридич|программист|программирован|'
    r'кредит|займ|инвести|крипт|научу|'
    r'реклам|заработок|заработа|'
    r'магазин|ассортимент|розниц|оптом|витрин|'
    r'автосервис|автомастер|шиномонтаж|автопокрас|автовыкуп|'
    r'бензин|дизтоплив|солярк|топлив|нефтепродукт|'
    r'продвижени|таргет|смм|smm|'
    r'маникюр|педикюр|ногт|ресниц|бров|тату|микроблейдинг|'
    r'стилист|визажист|косметолог|парикмахер|'
    r'массажист|массаж|депил|шугаринг|эпил|'
    r'ритуальн|памятник|гроб|'
    r'пассажир|легков|'
    r'фотосесс|фотограф(?!и[яиюе])|видеограф|видеосъем|ведущ|тамада|'
    r'торт|кондитер|'
    r'ломбард|скупк|выкуп|'
    r'казино|прогноз|ставк|'
    r'приворот|гадан|эзотер|астролог|'
    r'котят|щенк|собак|кошк|птиц|'
    r'салон|студия красот|студия ногт)',
    re.IGNORECASE
)

# ✅ Услуги тематики канала (БЕЗ бьюти — они в COMMERCIAL)
SERVICE_KEYWORDS = [
    "услуг", "ремонт", "мастер", "бригада", "разнорабоч", "подработк",
    "грузоперевоз", "перевозк", "грузчик", "монтаж", "демонтаж", "уборка",
    "сантехник", "электрик", "штукатур", "плиточник", "сварщик", "кровл",
    "фасад", "бетон", "кладк", "стяжк", "шпаклев", "поклейк", "натяжн",
    "бурени", "вывоз", "копка", "колю", "распиловк", "спил", "обрезк",
    "репетитор", "кладу", "делаю", "выполняю", "предлагаю", "занимаюсь",
    "работаю", "установк", "устанав"
]

SEARCH_KEYWORDS = ["ищу", "требуется", "нужен", "нужна", "найму", "ваканс"]

PHONE_PATTERN = re.compile(r'(\+\d[\d\s\-\(\)]{6,17}\d|\b8[\d\s\-\(\)]{9,15}\d)')

_file_cache = {}
MAX_CACHE_SIZE = 1000
MAX_IMAGE_SIZE = 512
HAMMING_MAX = 8


# ============================================================
# 🎓 ОБУЧЕНИЕ: примеры, размеченные админом кнопками (few-shot)
# Кэш обновляется фоновой задачей раз в 10 минут (без блокировки loop)
# ============================================================

_TRAIN_CACHE = {"text": ""}


_TRAIN_CACHE: dict[str, Any] = {"ts": 0.0, "text": ""}
_TRAIN_TTL = 600  # 10 минут


def fetch_training_examples(limit: int = 8) -> str:
    """Примеры обучения с кэшем 10 мин: БД дёргаем редко, а не на каждый пост."""
    now = time_module.monotonic()
    if (now - _TRAIN_CACHE["ts"]) < _TRAIN_TTL:
        return _TRAIN_CACHE["text"]
    try:
        rows = supabase.table("training_examples").select("example_text, category")\
            .order("created_at", desc=True).limit(limit).execute()
        if rows.data:
            lines = [
                f'- "{(r.get("example_text") or "")[:100].replace(chr(10), " ")}" → {r["category"]}'
                for r in rows.data
            ]
            _TRAIN_CACHE["text"] = "\n".join(lines)
        else:
            _TRAIN_CACHE["text"] = ""
        _TRAIN_CACHE["ts"] = now
    except Exception as e:
        print(f"⚠️ Не удалось получить примеры обучения: {e}")
    return _TRAIN_CACHE["text"]


async def refresh_training_examples():
    """Фоновое обновление кэша примеров обучения."""
    try:
        rows = await asyncio.to_thread(
            lambda: supabase.table("training_examples")
            .select("example_text, category")
            .order("created_at", desc=True).limit(8).execute()
        )
        if rows.data:
            lines = [
                f'- "{(r.get("example_text") or "")[:100].replace(chr(10), " ")}" → {r["category"]}'
                for r in rows.data
            ]
            _TRAIN_CACHE["text"] = "\n".join(lines)
        else:
            _TRAIN_CACHE["text"] = ""
    except Exception as e:
        print(f"⚠️ Не удалось обновить примеры обучения: {e}")


async def _notify_admin(bot, text: str):
    if not bot or not ADMIN_ID:
        return
    try:
        await bot.send_message(chat_id=ADMIN_ID, text=text, parse_mode="HTML")
    except Exception:
        pass


async def _groq_raw(messages: list, temperature: float = 0.1) -> str | None:
    """Вызов Groq с автоперебором моделей при 404/недоступности."""
    for model in GROQ_MODELS:
        try:
            print(f"🔍 Groq попытка (модель: {model})...")
            response = await asyncio.to_thread(
                groq_client.chat.completions.create,
                model=model,
                messages=messages,
                temperature=temperature,
                response_format={"type": "json_object"}
            )
            print(f"📩 Groq ({model}) ответил")
            return response.choices[0].message.content
        except Exception as e:
            err = str(e).lower()
            if any(k in err for k in ["model_not_found", "does not exist", "404", "decommissioned", "not found"]):
                print(f"⚠️ Модель {model} недоступна — пробую следующую...")
                continue
            print(f"❌ Groq ({model}) ошибка: {e}")
            continue
    print("❌ Все модели Groq недоступны!")
    return None


async def _download_file(file_id: str, bot) -> bytes | None:
    if file_id in _file_cache:
        return _file_cache[file_id]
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
            img.thumbnail((MAX_IMAGE_SIZE, MAX_IMAGE_SIZE), _RESAMPLE)
        buf = io.BytesIO()
        img.save(buf, format='JPEG', quality=70)
        result = buf.getvalue()
        print(f"📸 Фото сжато: {len(img_bytes)} → {len(result)} байт")
        return result
    except Exception as e:
        print(f"⚠️ Ошибка сжатия: {e}")
        return img_bytes


# ============================================================
# 🔖 ПЕРЦЕПТУАЛЬНЫЙ ХЕШ ФОТО (дубли перезагруженных картинок)
# ============================================================

def perceptual_hash(img_bytes: bytes) -> str | None:
    try:
        img = Image.open(io.BytesIO(img_bytes)).convert('L')
        img = img.resize((9, 8), _RESAMPLE)
        px = img.tobytes()
        bits = []
        for r in range(8):
            for c in range(8):
                bits.append('1' if px[r * 9 + c] > px[r * 9 + c + 1] else '0')
        return ''.join(bits)
    except Exception as e:
        print(f"⚠️ Ошибка хеша фото: {e}")
        return None


def hash_distance(h1: str, h2: str) -> int:
    if not h1 or not h2 or len(h1) != len(h2):
        return 999
    return sum(a != b for a, b in zip(h1, h2))


async def compute_image_hash(file_id: str, bot) -> str | None:
    data = await _download_file(file_id, bot)
    if not data:
        return None
    return perceptual_hash(data)


# ============================================================
# ПРОМПТЫ
# ============================================================

def _build_vision_prompt(knowledge: str, message_text: str) -> str:
    examples = fetch_training_examples()
    examples_block = f"\nПРИМЕРЫ, ПРОВЕРЕННЫЕ АДМИНОМ (учитывай их в первую очередь):\n{examples}\n" if examples else ""
    return f"""Ты — ИИ-модератор чата "Шабашка DNR" (Донецк, Макеевка). Классифицируй сообщение.

База знаний о канале:
{knowledge}
{examples_block}
ТЕМАТИКА КАНАЛА: стройка, ремонт, отделка, установка дверей/окон как УСЛУГА, перевозки грузов, уборка, разнорабочие, сварка, распил, вывоз мусора.

КАТЕГОРИИ:
- SERVICE: человек ПРЕДОСТАВЛЯЕТ услуги из тематики канала.
- SEARCH: человек ИЩЕТ мастера/работника.
- COMMERCIAL: всё остальное.

КРИТИЧЕСКИ ВАЖНО (= COMMERCIAL):
- ВОПРОСЫ о публикации/условиях/цене размещения ("какие условия", "чтоб опубликовали", "сколько стоит размещение") = COMMERCIAL.
- МАГАЗИНЫ И ПРОДАЖА ТОВАРОВ: двери/окна/мебель/материалы как товар, "большой выбор", "ассортимент", "в наличии", "каталог".
- Офф-топ и бьюти/бытовые услуги: маникюр, педикюр, ногти, ресницы, брови, тату, парикмахер, стилист, косметолог, массаж, депиляция, ритуальные услуги, пассажирские перевозки и автоуслуги, фото/видеосъёмка, ведущие, торты/еда, животные.
- Видео, шортс и GIF никогда не публикуются автоматически — только ручная проверка.
- Финансы: обналичка, "помогу заработать", "дам денег", кредиты, займы, крипта.
- Ссылки (http, www, t.me), реклама других каналов, мемы, болтовня.

КРИТИЧЕСКИ ВАЖНО (= SERVICE):
- Свои услуги/работы из тематики (включая установку дверей/окон как работу), даже с ценами, телефонами, Viber/WhatsApp/Telegram, @контактом.
- На фото видны выполненные работы, инструменты, прайс на УСЛУГИ, рекламный баннер СВОЕЙ услуги с телефоном = SERVICE.

ИНСТРУКЦИЯ ПО РАССУЖДЕНИЮ:
1. Это вопрос о публикации, товар/магазин или услуга из тематики?
2. Сравни с примерами админа выше.
3. Оцени уверенность 0-100; если <50 → COMMERCIAL.

Сообщение: "{message_text or '(фото без текста)'}"

Ответь СТРОГО в JSON (кратко!):
{{"category": "SERVICE|SEARCH|COMMERCIAL", "reason": "максимум 15 слов", "thinking": "1. ... 2. ... (максимум 25 слов)", "confidence": 85}}"""


def _parse_json_response(text: str) -> dict | None:
    """Извлекает JSON, умеет восстанавливать ОБРЕЗАННЫЙ ответ модели."""
    if not text:
        return None
    text = text.strip()
    if text.startswith("```"):
        nl = text.find("\n")
        text = text[nl + 1:] if nl != -1 else text[3:]
    if text.endswith("```"):
        text = text[:-3]
    text = text.strip()

    # Попытки восстановить обрезанный JSON
    for attempt_text in [text, text + '"', text + '"}', text + '"}}', text + '}}']:
        try:
            parsed = json.loads(attempt_text)
            category = parsed.get("category", "COMMERCIAL")
            if category not in ["SERVICE", "SEARCH", "COMMERCIAL"]:
                category = "COMMERCIAL"
            try:
                confidence = max(0, min(100, int(parsed.get("confidence", 50))))
            except Exception:
                confidence = 50
            return {
                "category": category,
                "reason": parsed.get("reason", ""),
                "thinking": parsed.get("thinking", ""),
                "confidence": confidence
            }
        except json.JSONDecodeError:
            continue
    return None


# ============================================================
# БЫСТРЫЕ ПРОВЕРКИ (до ИИ)
# ============================================================

def _check_links(text: str) -> dict | None:
    if not text:
        return None
    m = URL_PATTERN.search(text) or DOMAIN_PATTERN.search(text)
    if m:
        return {
            "category": "COMMERCIAL",
            "reason": f"Обнаружена ссылка: {m.group(0)}",
            "thinking": "1. Найдена ссылка\n2. Ссылки = спам/реклама\n3. COMMERCIAL",
            "confidence": 100
        }
    return None


def _check_commercial(text: str) -> dict | None:
    if not text:
        return None
    lower = text.lower()
    for ph in COMMERCIAL_PHRASES:
        if ph in lower:
            return {
                "category": "COMMERCIAL",
                "reason": f"Коммерческая фраза: {ph}",
                "thinking": f"1. Фраза «{ph}» = магазин/спам\n2. COMMERCIAL",
                "confidence": 100
            }
    m = COMMERCIAL_WORDS_PATTERN.search(text)
    if m:
        return {
            "category": "COMMERCIAL",
            "reason": f"Коммерческое слово: {m.group(0)}",
            "thinking": f"1. Слово «{m.group(0)}» = товар/офф-топ\n2. COMMERCIAL",
            "confidence": 100
        }
    return None


def _quick_service_check(text: str) -> dict | None:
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
                "reason": f"Быстрая проверка: услуги с контактом (слово: {kw})",
                "thinking": f"1. Слово «{kw}» = услуга\n2. Есть телефон\n3. SERVICE",
                "confidence": 100
            }
    return None


# ============================================================
# 1) GEMINI VISION — ПЕРВЫЙ (ключ рабочий, модели 2.5, ретрай 503)
# ============================================================

async def _classify_with_gemini(message_text: str, images: list, chat_id: int, bot=None) -> dict | None:
    if not GEMINI_API_KEY:
        return None
    knowledge = await get_channel_knowledge(chat_id)
    prompt = _build_vision_prompt(knowledge, message_text)

    parts: list = []
    for img_bytes in images:
        b64 = base64.b64encode(img_bytes).decode('utf-8')
        parts.append({"inline_data": {"mime_type": "image/jpeg", "data": b64}})
    parts.append({"text": prompt})

    payload = {
        "contents": [{"parts": parts}],
        "generationConfig": {"temperature": 0.1, "maxOutputTokens": 600, "responseMimeType": "application/json"}
    }

    gemini_models = ["gemini-2.5-flash-lite", "gemini-2.5-flash", "gemini-flash-latest", "gemini-2.5-pro"]
    for gmodel in gemini_models:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{gmodel}:generateContent?key={GEMINI_API_KEY}"
        for attempt, delay in enumerate([0, 6], 1):
            try:
                print(f"🔍 Gemini ({gmodel}) попытка {attempt}...")
                async with httpx.AsyncClient(timeout=40) as client:
                    resp = await client.post(url, json=payload)
                    if resp.status_code == 404:
                        print(f"⚠️ Gemini {gmodel} не существует (404) — следующая модель")
                        break
                    if resp.status_code in (429, 503):
                        print(f"⚠️ Gemini {gmodel} HTTP {resp.status_code} (перегруз) — ждём и повторяем")
                        await asyncio.sleep(delay + 3)
                        continue
                    resp.raise_for_status()
                    data = resp.json()
                    text = data["candidates"][0]["content"]["parts"][0]["text"]
                    print(f"📩 Gemini ответил ({gmodel}): {text[:100]}")
                    result = _parse_json_response(text)
                    if result:
                        return result
                    print("⚠️ Gemini: невалидный JSON — следующая модель")
                    break
            except httpx.HTTPStatusError as e:
                code = e.response.status_code
                print(f"❌ Gemini HTTP {code}: {e.response.text[:150]}")
                if code in (429, 503):
                    await asyncio.sleep(delay + 3)
                    continue
                break
            except Exception as e:
                print(f"❌ Gemini ошибка ({gmodel}): {e}")
                break
    print("❌ Gemini не справился → Qwen")
    return None


# ============================================================
# 2) QWEN VISION — актуальные модели qwen3-vl / qwen2.5-vl
# ============================================================

async def _classify_with_qwen(message_text: str, images: list, chat_id: int, bot=None) -> dict | None:
    if not QWEN_API_KEY:
        return None
    knowledge = await get_channel_knowledge(chat_id)
    prompt = _build_vision_prompt(knowledge, message_text)

    content: list = [{"type": "text", "text": prompt}]
    for img_bytes in images:
        b64 = base64.b64encode(img_bytes).decode('utf-8')
        content.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}})

    headers = {"Authorization": f"Bearer {QWEN_API_KEY}", "Content-Type": "application/json"}
    models_to_try = [
        "qwen3-vl-plus", "qwen3-vl-flash",
        "qwen2.5-vl-72b-instruct", "qwen2.5-vl-32b-instruct",
        "qwen-vl-max", "qwen-vl-plus",
    ]
    urls_to_try = [
        "https://dashscope-intl.aliyuncs.com/compatible-mode/v1/chat/completions",
        "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions",
    ]

    for url in urls_to_try:
        for model_name in models_to_try:
            payload = {
                "model": model_name,
                "messages": [{"role": "user", "content": content}],
                "temperature": 0.1,
                "max_tokens": 600
            }
            try:
                print(f"🔍 Qwen Vision ({model_name})...")
                async with httpx.AsyncClient(timeout=30) as client:
                    resp = await client.post(url, json=payload, headers=headers)
                    if resp.status_code == 401:
                        print("⚠️ Qwen 401 — пробую другой регион")
                        break
                    if resp.status_code == 429:
                        print("⚠️ Qwen 429 — следующая модель")
                        continue
                    if resp.status_code != 200:
                        print(f"⚠️ Qwen {model_name} HTTP {resp.status_code}: {resp.text[:120]}")
                        continue
                    data = resp.json()
                    text = data["choices"][0]["message"]["content"]
                    print(f"📩 Qwen ответил ({model_name}): {text[:100]}")
                    result = _parse_json_response(text)
                    if result:
                        return result
                    print("⚠️ Qwen: невалидный JSON — пробую дальше")
                    continue
            except Exception as e:
                print(f"❌ Qwen ошибка ({model_name}): {e}")
                continue
    print("❌ Qwen не справился → Zhipu")
    return None


# ============================================================
# 3) ZHIPU VISION — vision-модели glm-4.5v для api.z.ai
# ============================================================

async def _classify_with_zhipu(message_text: str, images: list, chat_id: int, bot=None) -> dict | None:
    if not ZHIPU_API_KEY:
        return None
    knowledge = await get_channel_knowledge(chat_id)
    prompt = _build_vision_prompt(knowledge, message_text)

    content: list = [{"type": "text", "text": prompt}]
    for img_bytes in images:
        b64 = base64.b64encode(img_bytes).decode('utf-8')
        content.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}})

    url = "https://api.z.ai/api/paas/v4/chat/completions"
    headers = {"Authorization": f"Bearer {ZHIPU_API_KEY}", "Content-Type": "application/json"}
    vision_models = ["glm-4.5v", "glm-4.6v", "glm-4v-flash", "glm-4v-plus"]

    for model_name in vision_models:
        payload = {
            "model": model_name,
            "messages": [{"role": "user", "content": content}],
            "temperature": 0.1,
            "max_tokens": 600
        }
        try:
            print(f"🔍 Zhipu Vision ({model_name})...")
            async with httpx.AsyncClient(timeout=30) as client:
                resp = await client.post(url, json=payload, headers=headers)
                if resp.status_code == 429:
                    print("⚠️ Zhipu 429 — пробую следующую модель")
                    continue
                if resp.status_code != 200:
                    print(f"⚠️ Zhipu {model_name} HTTP {resp.status_code}: {resp.text[:120]}")
                    continue
                data = resp.json()
                text = data["choices"][0]["message"]["content"]
                print(f"📩 Zhipu ответил ({model_name}): {text[:100]}")
                result = _parse_json_response(text)
                if result:
                    return result
                print("⚠️ Zhipu: невалидный JSON — пробую дальше")
                continue
        except Exception as e:
            print(f"❌ Zhipu ошибка ({model_name}): {e}")
            continue
    print("❌ Zhipu не справился")
    return None


# ============================================================
# 4) GROQ TEXT — финальный фолбэк +few-shot примеры админа
# ============================================================

async def _classify_with_groq_text(message_text: str, chat_id: int, bot=None) -> dict:
    knowledge = await get_channel_knowledge(chat_id)
    examples = fetch_training_examples()
    examples_block = f"\nПРИМЕРЫ, ПРОВЕРЕННЫЕ АДМИНОМ (учитывай в первую очередь):\n{examples}\n" if examples else ""

    prompt = f"""Ты — ИИ-модератор чата "Шабашка DNR" (Донецк, Макеевка). Классифицируй сообщение.

База знаний о канале:
{knowledge}
{examples_block}
ТЕМАТИКА КАНАЛА: стройка, ремонт, отделка, установка дверей/окон как УСЛУГА, перевозки грузов, уборка, разнорабочие, сварка, распил, вывоз мусора.

КАТЕГОРИИ:
- SERVICE: предлагает услуги ИЗ ТЕМАТИКИ канала.
- SEARCH: ищет мастера/работника.
- COMMERCIAL: всё остальное.

КРИТИЧЕСКИ ВАЖНО (= COMMERCIAL):
- ВОПРОСЫ о публикации/условиях/цене размещения.
- МАГАЗИНЫ/ТОВАРЫ: двери, окна, мебель, материалы; "большой выбор", "ассортимент", "в наличии", "каталог".
- Офф-топ и бьюти/бытовые услуги: маникюр, педикюр, ногти, ресницы, брови, тату/микроблейдинг, парикмахер, стилист, косметолог, массаж, депиляция, ритуальные услуги, пассажирские перевозки и автоуслуги, фото/видеосъёмка, ведущие, торты/еда, животные.
- Видео, шортс и GIF никогда не публикуются автоматически — только ручная проверка.
- Финансы: обналичка, "помогу заработать", "дам денег", кредиты, крипта.
- Ссылки, реклама, мемы, болтовня.

КРИТИЧЕСКИ ВАЖНО (= SERVICE):
- Свои услуги из тематики (включая установку дверей/окон как работу), даже с ценами, телефонами, Viber/WhatsApp, @контактом.

ИНСТРУКЦИЯ: 1) вопрос о публикации, товар/магазин или услуга из тематики? 2) сравни с примерами админа; 3) уверенность 0-100; <50 → COMMERCIAL.

Сообщение: "{message_text}"

Ответь СТРОГО в JSON (кратко!):
{{"category": "SERVICE|SEARCH|COMMERCIAL", "reason": "максимум 15 слов", "thinking": "1. ... 2. ... (максимум 25 слов)", "confidence": 85}}"""

    try:
        raw_text = await _groq_raw([
            {"role": "system", "content": "Ты — модератор. Отвечай только валидным JSON."},
            {"role": "user", "content": prompt}
        ])
        if not raw_text:
            return {"category": "COMMERCIAL", "reason": "Все модели Groq недоступны", "thinking": "", "confidence": 0}
        result = _parse_json_response(raw_text)
        if result:
            print(f"📩 Groq Text: {result['category']} | {result['reason'][:60]} | conf={result['confidence']}%")
            return result
        print(f"⚠️ Groq вернул невалидный JSON: {raw_text[:100]}")
        return {"category": "COMMERCIAL", "reason": "Невалидный ответ ИИ", "thinking": "", "confidence": 0}
    except Exception as e:
        print(f"❌ Groq Text ошибка: {e}")
        return {"category": "COMMERCIAL", "reason": f"Ошибка ИИ: {e}", "thinking": "", "confidence": 0}


# ============================================================
# 🧠 ИИ-ПРОВЕРКА ДУБЛИКАТОВ (семантическая)
# ============================================================

async def is_duplicate_by_ai(new_text: str, old_texts: list) -> tuple:
    if not new_text or not old_texts:
        return (False, "")
    old_list = "\n".join(f"{i+1}. {t}" for i, t in enumerate(old_texts[:10]))
    prompt = f"""Ты — модератор доски объявлений. Является ли НОВОЕ объявление дубликатом любого из СТАРЫХ?
Правила: тот же смысл с изменённым телефоном/именем/правками = ДУБЛИКАТ; та же услуга повторно = ДУБЛИКАТ; другая услуга = НЕ дубликат.

СТАРЫЕ:
{old_list}

НОВОЕ: "{new_text}"

Ответь СТРОГО в JSON: {{"is_dup": true, "reason": "кратко"}} или {{"is_dup": false, "reason": "кратко"}}"""
    try:
        print("🧠 ИИ-проверка дубликата...")
        raw_text = await _groq_raw([{"role": "user", "content": prompt}], temperature=0.0)
        if not raw_text:
            return (False, "")
        data = json.loads(raw_text)
        is_dup = bool(data.get("is_dup", False))
        reason = data.get("reason", "")
        print(f"🧠 ИИ-дубль: {is_dup} | {reason[:60]}")
        return (is_dup, reason)
    except Exception as e:
        print(f"❌ Ошибка ИИ-дубля: {e}")
        return (False, "")


# ============================================================
# ГЛАВНЫЕ ФУНКЦИИ
# ============================================================

async def _classify_image(message_text: str, images: list, chat_id: int, bot=None) -> dict | None:
    """Цепочка: Gemini → Qwen → Zhipu."""
    for name, fn in [("Gemini", _classify_with_gemini), ("Qwen", _classify_with_qwen), ("Zhipu", _classify_with_zhipu)]:
        result = await fn(message_text, images, chat_id, bot=bot)
        if result:
            print(f"🤖 {name} Vision: {result['category']} | conf={result['confidence']}%")
            return result
    await _notify_admin(bot, "⚠️ <b>Все Vision API упали!</b> Gemini, Qwen, Zhipu не ответили.")
    return None


async def classify_message(message_text: str, chat_id: int, bot=None, file_id: str | None = None) -> dict:
    vision_failed = False  # ✅ ПЕРВАЯ СТРОКА — защита от UnboundLocalError

    # 1. Ссылки
    links = _check_links(message_text)
    if links:
        print(f"🔗 {links['reason']}")
        return links

    # 2. Коммерция
    commercial = _check_commercial(message_text)
    if commercial:
        print(f"💰 {commercial['reason']}")
        return commercial

    # 3. Быстрые услуги
    quick = _quick_service_check(message_text)
    if quick:
        print(f"⚡ {quick['reason']}")
        return quick

    # 4. Vision (если есть фото)
    if file_id and bot:
        print(f"📷 Есть фото (file_id={file_id[:20]}...), пробуем Vision API")
        img_bytes = await _download_file(file_id, bot)
        if img_bytes:
            compressed = _compress_image(img_bytes)
            result = await _classify_image(message_text, [compressed], chat_id, bot=bot)
            if result:
                return result
            vision_failed = True
            print("⚠️ Vision API не ответил, используем текст")
        else:
            vision_failed = True
            print("❌ Не удалось скачать фото, используем текст")
            await _notify_admin(bot, "⚠️ <b>Не удалось скачать фото</b> — классификация по тексту")

    # 5. Groq текст
    text = message_text or "(фото без текста)"
    res = await _classify_with_groq_text(text, chat_id, bot=bot)
    if vision_failed:
        res["vision_failed"] = True  # ✅ метка для main.py: фото не проанализировано
    return res


async def classify_album(combined_text: str, messages: list, chat_id: int, bot) -> dict:
    vision_failed = False  # ✅ ПЕРВАЯ СТРОКА — защита от UnboundLocalError

    # 1. Ссылки
    links = _check_links(combined_text)
    if links:
        print(f"🔗 (альбом) {links['reason']}")
        return links

    # 2. Коммерция
    commercial = _check_commercial(combined_text)
    if commercial:
        print(f"💰 (альбом) {commercial['reason']}")
        return commercial

    # 3. Быстрые услуги
    quick = _quick_service_check(combined_text)
    if quick:
        print(f"⚡ (альбом) {quick['reason']}")
        return quick

    # 4. Vision для первого фото альбома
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
                    vision_failed = True
                    print("⚠️ Vision API не ответил на альбом, используем текст")
                else:
                    vision_failed = True
                    print("❌ Не удалось скачать фото из альбома")
                break

    # 5. Groq текст
    text = combined_text or "(фото без текста)"
    res = await _classify_with_groq_text(text, chat_id, bot=bot)
    if vision_failed:
        res["vision_failed"] = True
    return res