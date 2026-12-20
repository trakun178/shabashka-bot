import os
import re
import httpx
import html as html_lib
import asyncio
import time as time_module
import sys
from datetime import datetime, date, timedelta, time as dt_time
from dotenv import load_dotenv
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application, CommandHandler, MessageHandler, filters,
    ContextTypes, CallbackQueryHandler, TypeHandler
)
from supabase import create_client  # type: ignore
from pytz import timezone as pytz_timezone

from knowledge import learn_channel_knowledge, get_channel_knowledge
from classifier import (
    classify_message, classify_album, is_duplicate_by_ai,
    compute_image_hash, hash_distance, refresh_training_examples
)
from schedule import is_working_hours, notify_schedule_change, MOSCOW_TZ

load_dotenv()

# ✅ Читаемый лог: stdout и stderr без буферизации
try:
    sys.stdout.reconfigure(line_buffering=True)   # type: ignore
    sys.stderr.reconfigure(line_buffering=True)   # type: ignore
except Exception:
    pass

# === ПЕРЕМЕННЫЕ ОКРУЖЕНИЯ ===
BOT_TOKEN = os.getenv('BOT_TOKEN') or ''
SUPABASE_URL = os.getenv('SUPABASE_URL') or ''
SUPABASE_KEY = os.getenv('SUPABASE_KEY') or ''
GROQ_API_KEY = os.getenv('GROQ_API_KEY') or ''
SOURCE_CHAT_ID = int(os.getenv('SOURCE_CHAT_ID') or '0')
TARGET_CHANNEL_ID = int(os.getenv('TARGET_CHANNEL_ID') or '0')
ADMIN_USER_ID = int(os.getenv('ADMIN_USER_ID') or '0')
PORT = int(os.getenv('PORT', 8080))
URL = os.getenv('RENDER_EXTERNAL_URL', 'https://shabashka-bot.onrender.com')

MESSAGE_CHANNEL_ID = os.getenv('MESSAGE_CHANNEL_ID')
if MESSAGE_CHANNEL_ID:
    MESSAGE_CHANNEL_ID = int(MESSAGE_CHANNEL_ID)
else:
    MESSAGE_CHANNEL_ID = int(str(TARGET_CHANNEL_ID).replace("-100", "-207", 1))

if not all([BOT_TOKEN, SUPABASE_URL, SUPABASE_KEY, GROQ_API_KEY, ADMIN_USER_ID]):
    raise ValueError("❌ Не все переменные окружения установлены! Проверьте .env")

supabase = create_client(SUPABASE_URL, SUPABASE_KEY)
# ✅ Жёсткий таймаут ВСЕХ запросов Supabase: зависшее соединение больше не убьёт бота
try:
    import httpx as _httpx
    supabase.postgrest.session.timeout = _httpx.Timeout(15.0)
    print("✅ Таймаут Supabase-запросов: 15 сек")
except Exception as e:
    print(f"⚠️ Не удалось поставить таймаут postgrest: {e}")
MSK = pytz_timezone('Europe/Moscow')


# ============================================================
# 🔌 ОБЁРТКА ДЛЯ SUPABASE: синхронный вызов в отдельном потоке
# ============================================================

async def db(call):
    """Синхронный вызов Supabase в отдельном потоке: зависание не блокирует бота."""
    return await asyncio.to_thread(call)


PHONE_PATTERN = re.compile(r'(\+\d[\d\s\-\(\)]{6,17}\d|\b8[\d\s\-\(\)]{9,15}\d)')

ADMIN_KEYWORDS = [
    'заблокирован', 'забанен', 'бан', 'предупреждение', 'варн',
    'приветств', 'добро пожаловать', 'правила', 'админ',
    'мут', 'тишина', 'ограничение', 'удалено'
]

PRICE_KEYWORDS = [
    "сколько стоит разместить", "сколько стоит реклама", "сколько стоит объявление",
    "сколько стоит пост", "можно разместить", "стоит разместить",
    "как опубликовать", "как добавить объявление",
    "цена размещения", "цена объявления", "цена поста",
    "реклама в канале", "реклама в группе"
]
PRICE_QUESTION_KEYWORDS = [
    "сколько стоит разместить", "сколько стоит объявление", "сколько стоит реклама",
    "можно разместить", "как опубликовать", "как добавить объявление",
    "стоит разместить", "цена размещения", "цена объявления"
]
DIALOG_KEYWORDS = ["здравствуйте", "привет", "добрый день", "добрый вечер", "доброе утро", "здравствуй", "ку", "хай", "здаров"]

JUNK_WORDS = [
    'ок', 'окей', 'спс', 'спасибо', 'да', 'нет', 'ага', 'угу', 'норм',
    'понял', 'понятно', 'ясно', 'ладно', 'хорошо', '+', 'плюс', 'минус'
]

EMOJI_PATTERN = re.compile(
    "["
    "\U0001F600-\U0001F64F"
    "\U0001F300-\U0001F5FF"
    "\U0001F680-\U0001F6FF"
    "\U0001F1E0-\U0001F1FF"
    "\U00002702-\U000027B0"
    "\U000024C2-\U0001F251"
    "\U0001f926-\U0001f937"
    "\U00010000-\U0010ffff"
    "\u2640-\u2642"
    "\u2600-\u2B55"
    "\u200d"
    "\u23cf"
    "\u23e9"
    "\u231a"
    "\ufe0f"
    "\u3030"
    "]+", flags=re.UNICODE
)

META_QUESTION_PATTERNS = [
    r"как\s*(можно\s*)?(опубликовать|разместить|подать|добавить)",
    r"как\s*(мне\s*)?(сделать|создать)\s*объявлени",
    r"(сколько|какая|кака|какой|почем)\w*\s*(стоит|стоимость|цена)\s*.{0,25}(размест|публикац|объявлени|пост|реклам)",
    r"(размест|публикац|объявлени|пост|реклам).{0,30}(стоит|стоимость|цена|сколько)",
    r"стоимость\s*(объявлени|публикаци|размещени)",
    r"можно\s*(ли\s*)?(опубликовать|разместить)",
    r"хочу\s*(разместить|опубликовать)",
    r"подскажите.*?(опубликовать|разместить|стоимость|цена)",
    r"(какие|каковы|каких)\s*.{0,30}услови",
    r"услови.{0,60}(опублик|размест|публикац)",
    r"(чтоб|чтобы)\s*.{0,40}(опублик|размест)",
    r"(опублик|размест|публикац).{0,60}(услови|стоимость|цена|сколько)",
    r"что\s*(нужно|надо)\s*.{0,40}(опублик|размест)",
    r"как\s*попасть\s*в\s*(канал|чат)",
    r"извините\s*за\s*беспокойство",
]

OFFER_WORDS = [
    "ищу", "требуется", "нужен", "нужна", "найму", "ваканс",
    "услуг", "ремонт", "монтаж", "перевоз", "груз", "уборк",
    "кладк", "штукатур", "электрик", "сантехник", "свар", "кровл",
    "делаю", "выполняю", "предлагаю", "занимаюсь", "бригада", "мастер"
]

WORK_LOCK_HOURS = 24
DELAY_SECONDS = 60
AUTO_PUBLISH_CONFIDENCE = 85
HAMMING_MAX = 8
FORCE_REVIEW_MEDIA = ('video', 'video_note', 'animation')  # 🎬 всегда ручная проверка
BAN_CACHE_TTL = 300

album_cache = {}
ALBUM_CACHE_TTL = 90
album_review_cache = {}
single_review_cache = {}
_ban_cache = {}


# === ФИЛЬТРЫ МУСОРА ===

def is_only_emoji(text: str) -> bool:
    if not text or not text.strip():
        return False
    cleaned = EMOJI_PATTERN.sub('', text).strip()
    cleaned = re.sub(r'[\s\.\!\?\,\;\:]+', '', cleaned)
    return len(cleaned) == 0


def is_short_junk(text: str) -> bool:
    if not text:
        return False
    lower = text.strip().lower().rstrip('.!?')
    if len(text.strip()) <= 12 and lower in JUNK_WORDS:
        return True
    return False


def is_junk_media(message) -> bool:
    """Игнор: стикеры — всегда; голосовые без текста."""
    if getattr(message, 'sticker', None):
        return True
    text = (message.text or message.caption or "").strip()
    if text:
        return False
    if getattr(message, 'voice', None):
        return True
    return False


def is_meta_question(text: str) -> bool:
    if not text:
        return False
    lower = text.lower()
    for pat in META_QUESTION_PATTERNS:
        if re.search(pat, lower):
            return True
    return False


def is_question_without_offer(text: str) -> bool:
    if not text:
        return False
    t = text.strip()
    if not (t.endswith('?') or t.endswith('?!') or t.endswith('?..')):
        return False
    if PHONE_PATTERN.search(t):
        return False
    lower = t.lower()
    if any(w in lower for w in OFFER_WORDS):
        return False
    place_words = ["размест", "опублик", "публикац", "реклам", "объявлени", "пост в", "в канал"]
    return any(w in lower for w in place_words)


async def is_service_message(message) -> bool:
    try:
        system_attrs = [
            'new_chat_members', 'left_chat_member', 'new_chat_title',
            'new_chat_photo', 'delete_chat_photo', 'pinned_message',
            'voice_chat_started', 'voice_chat_ended', 'voice_chat_members_invited',
            'group_chat_created', 'supergroup_chat_created',
            'migrate_from_chat_id', 'migrate_to_chat_id',
            'successful_payment', 'invoice',
            'forum_topic_created', 'forum_topic_closed',
            'forum_topic_reopened', 'forum_topic_edited',
            'video_chat_scheduled', 'video_chat_started',
            'video_chat_ended', 'video_chat_participants_invited',
            'web_app_data', 'message_auto_delete_timer_changed',
            'proximity_alert_triggered', 'users_shared', 'chat_shared',
            'boost_added', 'giveaway', 'giveaway_created',
            'giveaway_winners', 'giveaway_completed'
        ]
        for attr in system_attrs:
            if getattr(message, attr, None):
                return True

        has_media = any([
            getattr(message, 'photo', None),
            getattr(message, 'video', None),
            getattr(message, 'document', None),
            getattr(message, 'animation', None),
        ])
        if not has_media:
            text = (message.text or "").lower()
            for kw in ADMIN_KEYWORDS:
                if kw in text:
                    return True
    except Exception:
        pass
    return False


def get_message_content(message) -> tuple:
    text = message.text or message.caption or ""
    if message.photo:
        return (text, 'photo', message.photo[-1].file_id)
    elif message.video:
        return (text, 'video', message.video.file_id)
    elif message.document:
        return (text, 'document', message.document.file_id)
    elif message.audio:
        return (text, 'audio', message.audio.file_id)
    elif message.voice:
        return (text, 'voice', message.voice.file_id)
    elif message.video_note:
        return (text, 'video_note', message.video_note.file_id)
    elif message.animation:
        return (text, 'animation', message.animation.file_id)
    elif message.sticker:
        return (text, 'sticker', message.sticker.file_id)
    else:
        return (text, 'text', None)


async def extract_phone(text: str) -> str:
    if not text:
        return ""
    match = PHONE_PATTERN.search(text)
    if not match:
        return ""
    digits = re.sub(r'\D', '', match.group(1))
    if len(digits) == 11 and digits.startswith('8'):
        digits = '7' + digits[1:]
    return digits


def normalize_text(text: str) -> str:
    if not text:
        return ""
    t = text.lower()
    t = PHONE_PATTERN.sub(' ', t)
    t = re.sub(r'@[a-zA-Z0-9_]+', ' ', t)
    t = re.sub(r'https?://\S+|www\.\S+|t\.me/\S+|tg://\S+', ' ', t)
    t = re.sub(r'[^a-zа-яё0-9\s]', ' ', t)
    t = re.sub(r'\s+', ' ', t).strip()
    return t


def _fmt_thinking(classification: dict, limit: int = 400) -> str:
    thinking = (classification.get("thinking") or "").strip()
    if not thinking:
        return ""
    if len(thinking) > limit:
        thinking = thinking[:limit] + "…"
    return f"💭 <b>Рассуждения ИИ:</b>\n<i>{html_lib.escape(thinking)}</i>\n"


# ============================================================
# 🚫 БАН-ЛИСТ
# ============================================================

async def is_user_banned(user_id: int) -> bool:
    now = time_module.monotonic()
    cached = _ban_cache.get(user_id)
    if cached and now - cached[0] < BAN_CACHE_TTL:
        return cached[1]
    try:
        r = await db(lambda: supabase.table('banned_users').select('id').eq('user_id', user_id).limit(1).execute())
        val = bool(r.data)
    except Exception as e:
        print(f"❌ Ошибка проверки бана: {e}")
        val = False
    _ban_cache[user_id] = (now, val)
    return val


async def ban_user(user_id: int, username: str, admin_id: int, reason: str = "") -> bool:
    try:
        await db(lambda: supabase.table('banned_users').upsert(
            {'user_id': user_id, 'username': (username or '').lower(), 'banned_by': admin_id, 'reason': reason},
            on_conflict='user_id'
        ).execute())
        _ban_cache.pop(user_id, None)
        print(f"🚫 ЗАБАНЕН: @{username or user_id} (id {user_id})")
        return True
    except Exception as e:
        print(f"❌ Ошибка бана: {e}")
        return False


async def unban_user(user_id: int) -> bool:
    try:
        await db(lambda: supabase.table('banned_users').delete().eq('user_id', user_id).execute())
        _ban_cache.pop(user_id, None)
        print(f"✅ РАЗБАНЕН: id {user_id}")
        return True
    except Exception as e:
        print(f"❌ Ошибка разбана: {e}")
        return False


async def _resolve_user_id(context, arg: str) -> tuple:
    arg = (arg or '').strip().lstrip('@').lower()
    if not arg:
        return None, None
    # Сначала пробуем через Telegram API
    try:
        chat = await context.bot.get_chat(f"@{arg}")
        if chat and chat.id:
            return chat.id, (chat.username or arg).lower()
    except Exception:
        pass
    # Пробуем ID как число
    try:
        num = int(arg)
        return num, arg
    except Exception:
        pass
    # Ищем в БД по username
    for table in ['published_posts', 'moderation_queue']:
        try:
            r = await db(lambda t=table: supabase.table(t).select('user_id, username').eq('username', arg).limit(1).execute())
            if r.data:
                return r.data[0]['user_id'], arg
        except Exception:
            continue
    return None, None


# ============================================================
# 🧠 ПАМЯТЬ ПОСТА
# ============================================================

async def recall_category(text: str, image_hash: str) -> tuple | None:
    try:
        if image_hash:
            rows = await db(lambda: supabase.table('published_posts').select('post_type')
                            .eq('image_hash', image_hash)
                            .in_('post_type', ['SERVICE', 'SEARCH', 'COMMERCIAL'])
                            .order('published_at', desc=True).limit(1).execute())
            if rows.data:
                return (rows.data[0]['post_type'], 'фото')
        if text and len(text.strip()) > 10:
            rows = await db(lambda: supabase.table('published_posts').select('post_type')
                            .eq('post_text', text)
                            .in_('post_type', ['SERVICE', 'SEARCH', 'COMMERCIAL'])
                            .order('published_at', desc=True).limit(1).execute())
            if rows.data:
                return (rows.data[0]['post_type'], 'текст')
    except Exception as e:
        print(f"⚠️ Ошибка памяти: {e}")
    return None


async def check_duplicate_today(user_id: int, username: str, phone: str, text: str,
                                file_id: str | None = None, category: str = "", image_hash: str = "") -> tuple:
    now_msk = datetime.now(MSK)
    today_msk = now_msk.date()
    today_start = MSK.localize(datetime.combine(today_msk, datetime.min.time()))

    try:
        # 1. ДУБЛЬ ФОТО по хешу — для ЛЮБОЙ категории
        if image_hash:
            rows = await db(lambda: supabase.table('published_posts').select('image_hash, user_id')
                            .gte('published_at', today_start.isoformat())
                            .not_.is_('image_hash', 'null').execute())
            for r in (rows.data or []):
                old_hash = r.get('image_hash') or ''
                if old_hash and hash_distance(image_hash, old_hash) <= HAMMING_MAX:
                    who = "тем же пользователем" if r.get('user_id') == user_id else "другим пользователем"
                    return (False, f"Дубликат фото за сегодня ({who})")

        # 2. Дубль по file_id
        if file_id:
            try:
                dup = await db(lambda: supabase.table('published_posts').select('id')
                               .eq('file_id', file_id)
                               .gte('published_at', today_start.isoformat()).execute())
                if dup.data:
                    return (False, "Дубликат по медиафайлу")
            except Exception:
                pass

        if category not in ['SERVICE', 'SEARCH']:
            return (True, "OK")

        # 3. Точный дубль текста
        if text and len(text.strip()) > 10:
            dup = await db(lambda: supabase.table('published_posts').select('id')
                           .eq('post_text', text)
                           .gte('published_at', today_start.isoformat())
                           .lte('published_at', now_msk.isoformat()).execute())
            if dup.data:
                return (False, "Дубликат текста (уже было сегодня)")

        # 4. Дубль по телефону
        if phone:
            dup = await db(lambda: supabase.table('published_posts').select('id')
                           .eq('phone', phone).eq('post_type', category)
                           .gte('published_at', today_start.isoformat())
                           .lte('published_at', now_msk.isoformat()).execute())
            if dup.data:
                return (False, f"Дубликат по телефону ({category})")

        # 5. Умные дубли по постам пользователя за сегодня
        try:
            user_posts = await db(lambda: supabase.table('published_posts').select('post_text, post_type')
                                  .eq('user_id', user_id)
                                  .in_('post_type', ['SERVICE', 'SEARCH'])
                                  .gte('published_at', today_start.isoformat())
                                  .lte('published_at', now_msk.isoformat())
                                  .limit(20).execute())
            old_texts = [p['post_text'] for p in (user_posts.data or []) if p.get('post_text')]
        except Exception:
            old_texts = []

        if text and len(text.strip()) > 10 and old_texts:
            norm_new = normalize_text(text)
            if norm_new:
                for old in old_texts:
                    if normalize_text(old) == norm_new:
                        return (False, "Дубликат: тот же текст без контактов")
            is_dup, ai_reason = await is_duplicate_by_ai(text, old_texts)
            if is_dup:
                return (False, f"ИИ: дубликат ({ai_reason[:60]})")

        # 6. Лимиты: 1 SERVICE и 1 SEARCH в день на пользователя
        if category in ['SERVICE', 'SEARCH']:
            posts = await db(lambda: supabase.table('published_posts').select('id')
                             .eq('user_id', user_id).eq('post_type', category)
                             .gte('published_at', today_start.isoformat())
                             .lte('published_at', now_msk.isoformat()).execute())
            if posts.data and len(posts.data) >= 1:
                return (False, f"Лимит: 1 {category} в день на пользователя (@{username or user_id})")
    except Exception as e:
        print(f"❌ Ошибка проверки дублей: {e}")
        return (True, "OK")

    return (True, "OK")


async def is_user_in_work(user_id: int) -> dict | None:
    try:
        now_msk = datetime.now(MSK)
        result = await db(lambda: supabase.table('moderation_queue').select('*')
                          .eq('user_id', user_id)
                          .eq('status', 'in_progress')
                          .gt('expires_at', now_msk.isoformat())
                          .order('created_at', desc=True).limit(1).execute())
        if result.data:
            return result.data[0]
    except Exception as e:
        print(f"❌ Ошибка проверки moderation_queue: {e}")
    return None


async def add_to_moderation_queue(user_id: int, username: str | None, admin_id: int,
                                   chat_id: int, message_id: int,
                                   category: str, reason: str):
    try:
        expires_at = datetime.now(MSK) + timedelta(hours=WORK_LOCK_HOURS)
        await db(lambda: supabase.table('moderation_queue').insert({
            'user_id': user_id, 'username': username, 'admin_id': admin_id,
            'chat_id': chat_id, 'message_id': message_id,
            'category': category, 'reason': reason,
            'status': 'in_progress', 'expires_at': expires_at.isoformat()
        }).execute())
    except Exception as e:
        print(f"❌ Ошибка добавления в moderation_queue: {e}")


async def cleanup_expired_queue():
    try:
        now_msk = datetime.now(MSK)
        await db(lambda: supabase.table('moderation_queue').update({'status': 'expired'})
                 .eq('status', 'in_progress').lt('expires_at', now_msk.isoformat()).execute())
    except Exception as e:
        print(f"❌ Ошибка очистки очереди: {e}")


def cleanup_stale_albums():
    now = time_module.monotonic()
    stale_ids = [
        aid for aid, data in album_cache.items()
        if now - data.get('last_update', 0) > ALBUM_CACHE_TTL
    ]
    for aid in stale_ids:
        timer = album_cache[aid].get('timer')
        if timer and not timer.done():
            timer.cancel()
        del album_cache[aid]
        print(f"🧹 Очистка зависшего альбома: {aid}")


class FakeMessage:
    def __init__(self, msg_id: int, chat_id: int):
        self.message_id = msg_id
        self.chat_id = chat_id


async def save_post_to_db(message, forwarded, user_id, username, phone, text,
                          category, media_type, file_id, image_hash: str = ""):
    _msg = message or forwarded
    post_data = {
        'message_id': _msg.message_id if _msg else 0,
        'chat_id': _msg.chat_id if _msg and hasattr(_msg, 'chat_id') else 0,
        'user_id': user_id,
        'username': (username or '').lower(),
        'phone': phone,
        'post_text': text,
        'post_type': category,
        'published_at': datetime.now(MSK).isoformat(),
    }
    for col, val in [('media_type', media_type), ('file_id', file_id), ('image_hash', image_hash)]:
        if not val:
            continue
        try:
            await db(lambda c=col: supabase.table('published_posts').select(c).limit(1).execute())
            post_data[col] = val
        except Exception:
            pass
    try:
        await db(lambda: supabase.table('published_posts').insert(post_data).execute())
        print("✅ Сохранено в БД")
    except Exception as e:
        print(f"❌ Ошибка сохранения в БД: {e}")
        try:
            for col in ['media_type', 'file_id', 'image_hash']:
                post_data.pop(col, None)
            await db(lambda: supabase.table('published_posts').insert(post_data).execute())
        except Exception as e2:
            print(f"❌ Повторная ошибка сохранения: {e2}")


async def _route_as_question(message, chat_id, user_id, username, first_name, text, context):
    print(f"❓ [ВОПРОС] Это вопрос, а не объявление: {text[:60]}")
    try:
        if chat_id == MESSAGE_CHANNEL_ID:
            await context.bot.send_message(
                chat_id=chat_id, reply_to_message_id=message.message_id,
                text=f"Здравствуйте, {first_name}! Пришлите, пожалуйста, ваше объявление (текстом или фото) — я передам его на публикацию. Администратор ответит вам по цене и условиям лично."
            )
        else:
            await context.bot.send_message(
                chat_id=chat_id, reply_to_message_id=message.message_id,
                text=f"Здравствуйте, {first_name}! По вопросам публикации и стоимости объявлений — напишите в личные сообщения канала."
            )
        await context.bot.forward_message(chat_id=ADMIN_USER_ID, from_chat_id=chat_id, message_id=message.message_id)
        await context.bot.send_message(
            chat_id=ADMIN_USER_ID,
            text=f"❓ <b>Вопрос от подписчика (НЕ объявление)</b>\nПользователь: @{username or user_id}\nТекст: {html_lib.escape(text[:150])}\n<i>Бот НЕ опубликовал это в канал.</i>",
            parse_mode="HTML"
        )
    except Exception as e:
        print(f"❌ Ошибка обработки вопроса: {e}")


def _review_keyboard(cache_key: str, is_album: bool, user_id: int, chat_id: int, msg_id: int) -> InlineKeyboardMarkup:
    prefix_a = "album_approve_" if is_album else "approve_"
    prefix_r = "album_reject_" if is_album else "reject_"
    keyboard = [
        [
            InlineKeyboardButton("✅ Опубликовать", callback_data=f"{prefix_a}{cache_key}"),
            InlineKeyboardButton("❌ Отклонить", callback_data=f"{prefix_r}{cache_key}")
        ],
        [
            InlineKeyboardButton("🎓 Это УСЛУГА", callback_data=f"teachS_{cache_key}"),
            InlineKeyboardButton("🎓 Это КОММЕРЦИЯ", callback_data=f"teachC_{cache_key}")
        ],
        [
            InlineKeyboardButton("🚫 Забанить", callback_data=f"ban_{user_id:x}"),
            InlineKeyboardButton("✅ Разбанить", callback_data=f"unban_{user_id:x}")
        ],
        [
            InlineKeyboardButton("🛠 Беру в работу", callback_data=f"work_{user_id:x}_{chat_id:x}_{msg_id:x}")
        ]
    ]
    return InlineKeyboardMarkup(keyboard)


# === ОБРАБОТЧИКИ СООБЩЕНИЙ ===

async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.message
    if not message:
        return

    chat_id = message.chat_id
    user = message.from_user
    sender_chat = getattr(message, 'sender_chat', None)

    if getattr(message, 'reply_to_message', None):
        print("💬 [ИГНОР] Комментарий (ответ)")
        return

    if chat_id == SOURCE_CHAT_ID:
        print("   📍 Сообщение из ГРУППЫ")
        if sender_chat and sender_chat.id == TARGET_CHANNEL_ID:
            print("🔄 [ИГНОР] Пост от имени канала в группе")
            return
        if getattr(message, 'forward_origin', None):
            print("🔄 [ИГНОР] Пересланное в группе")
            return
    elif chat_id == TARGET_CHANNEL_ID or chat_id == MESSAGE_CHANNEL_ID:
        print("   📍 Сообщение из ЛИЧНЫХ СООБЩЕНИЙ КАНАЛУ")
    else:
        print(f"❌ [ИГНОР] Неизвестный chat_id: {chat_id}")
        return

    if await is_service_message(message):
        print("⚙️ [ИГНОР] Служебное сообщение")
        return

    if not user:
        print("⚠️ [ИГНОР] Нет from_user")
        return
    if user.is_bot:
        print(f"🤖 [ИГНОР] Сообщение от бота (@{user.username or user.id})")
        return

    user_id = user.id
    username = user.username
    first_name = user.first_name or "друг"

    # 🌙 Ночной режим: с 23:46 до 07:07 бот молчит
    if not is_working_hours():
        print(f"🌙 [НОЧЬ] Сообщение в нерабочее время — игнорируется")
        return

    # 🚫 БАН: карточка админу с пометкой, в канал НЕ публикуется
    if user_id != ADMIN_USER_ID and await is_user_banned(user_id):
        print(f"🚫 [БАН] @{username or user_id} забанен — карточка админу с пометкой")
        try:
            fwd = await context.bot.forward_message(chat_id=ADMIN_USER_ID, from_chat_id=chat_id, message_id=message.message_id)
            await context.bot.send_message(
                chat_id=ADMIN_USER_ID,
                text=(
                    f"🚫 <b>ЗАБАНЕН!</b> Пост НЕ опубликован и НЕ переслан в канал.\n"
                    f"Пользователь: @{username or user_id}\n"
                    f"<i>Карточка только для видимости. Разбан: /unban @{username or ''} или кнопка.</i>"
                ),
                reply_to_message_id=fwd.message_id,
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("✅ Разбанить", callback_data=f"unban_{user_id:x}")]
                ]),
                parse_mode="HTML"
            )
        except Exception as e:
            print(f"❌ Ошибка карточки забаненного: {e}")
        return

    text, media_type, file_id = get_message_content(message)

    if is_junk_media(message):
        print(f"🗑 [ИГНОР] Мусорное медиа: {media_type}")
        return
    if text and is_only_emoji(text):
        print(f"😂 [ИГНОР] Только эмодзи: {text[:30]}")
        return
    if text and is_short_junk(text):
        print(f"🗑 [ИГНОР] Короткое бессмысленное: {text[:30]}")
        return
    if not text and not file_id:
        print("⚠️ [ИГНОР] Пустое сообщение")
        return

    if text and (is_meta_question(text) or is_question_without_offer(text)):
        await _route_as_question(message, chat_id, user_id, username, first_name, text, context)
        return

    lower_text = (text or "").lower()

    if chat_id == MESSAGE_CHANNEL_ID:
        if any(kw in lower_text for kw in PRICE_KEYWORDS):
            try:
                await context.bot.send_message(
                    chat_id=chat_id, reply_to_message_id=message.message_id,
                    text=f"Здравствуйте, {first_name}! Пришлите, пожалуйста, ваше объявление или пост (текстом или фото)."
                )
                print(f"💬 Ответили на вопрос о цене (ЛС): {user_id}")
            except Exception as e:
                print(f"❌ НЕ СМОГ ответить в ЛС канала: {e}")
            return
    else:
        if any(kw in lower_text for kw in PRICE_QUESTION_KEYWORDS):
            try:
                await context.bot.send_message(
                    chat_id=chat_id, reply_to_message_id=message.message_id,
                    text=f"Здравствуйте, {first_name}! По вопросам цены и размещения объявлений — напишите в личные сообщения канала."
                )
                await context.bot.send_message(
                    chat_id=ADMIN_USER_ID,
                    text=f"💬 <b>Вопрос о цене в группе</b>\nПользователь: @{username or user_id}\nТекст: {html_lib.escape(text[:100])}",
                    parse_mode="HTML"
                )
            except Exception as e:
                print(f"❌ Ошибка ответа на вопрос о цене: {e}")
            return

    if chat_id == MESSAGE_CHANNEL_ID:
        is_media = bool(file_id)
        is_short_dialog = len(lower_text) < 30 and any(kw in lower_text for kw in DIALOG_KEYWORDS)
        if is_short_dialog and not is_media:
            try:
                await context.bot.forward_message(chat_id=ADMIN_USER_ID, from_chat_id=chat_id, message_id=message.message_id)
                await context.bot.send_message(
                    chat_id=ADMIN_USER_ID,
                    text=f"💬 <b>Вопрос от подписчика</b>\nПользователь: @{username or user_id}\nНапишите ему в личку канала, чтобы ответить.",
                    parse_mode="HTML"
                )
                await add_to_moderation_queue(
                    user_id=user_id, username=username, admin_id=ADMIN_USER_ID,
                    chat_id=chat_id, message_id=message.message_id,
                    category="dialog", reason="Общение с админом"
                )
                await context.bot.send_message(
                    chat_id=chat_id, reply_to_message_id=message.message_id,
                    text="Здравствуйте! Я переслал ваше сообщение администратору. Если вы хотите опубликовать объявление — просто пришлите его текстом или фото."
                )
                print(f"💬 Переслали диалог от {user_id} админу")
            except Exception as e:
                print(f"❌ Ошибка пересылки диалога: {e}")
            return

    media_group_id = getattr(message, 'media_group_id', None)
    if media_group_id:
        print(f"📸 Получено фото из альбома: {media_group_id}")
        if media_group_id not in album_cache:
            album_cache[media_group_id] = {
                'messages': [], 'timer': None,
                'last_update': time_module.monotonic(),
                'chat_id': chat_id, 'context': context,
                'user_id': user_id, 'username': username,
            }
        album_cache[media_group_id]['messages'].append(message)
        album_cache[media_group_id]['last_update'] = time_module.monotonic()
        old_timer = album_cache[media_group_id]['timer']
        if old_timer and not old_timer.done():
            old_timer.cancel()

        async def wait_and_process(album_id):
            await asyncio.sleep(3)
            if album_id in album_cache:
                album_data = album_cache[album_id]
                print(f"⏰ Обрабатываем альбом {album_id} ({len(album_data['messages'])} фото)")
                await handle_album(
                    album_data['chat_id'], album_data['messages'],
                    album_data['user_id'], album_data['username'], album_data['context'],
                )
                if album_id in album_cache:
                    del album_cache[album_id]

        album_cache[media_group_id]['timer'] = asyncio.create_task(wait_and_process(media_group_id))
        return

    print(f"⏳ Ждём {DELAY_SECONDS} секунд перед обработкой...")
    await asyncio.sleep(DELAY_SECONDS)
    print(f"✅ Передаём в обработку: user={user_id}, media={media_type}")
    await process_single_message(message, user_id, username, text, media_type, file_id, context)


async def handle_album(chat_id, messages, user_id, username, context):
    if not messages:
        return

    # 🌙 Ночной режим
    if not is_working_hours():
        print(f"🌙 [НОЧЬ] Альбом в нерабочее время — игнорируется")
        return

    print(f"📦 Обработка альбома: {len(messages)} медиа")
    first_msg = messages[0]
    all_media = []
    combined_text = ""
    for msg in messages:
        text, media_type, file_id = get_message_content(msg)
        if file_id:
            all_media.append((media_type, file_id))
        if text:
            combined_text += text + "\n"
    print(f"✅ Альбом собран: {len(all_media)} медиа, текст: {len(combined_text)} симв.")

    if user_id != ADMIN_USER_ID and await is_user_banned(user_id):
        print(f"🚫 [БАН] @{username or user_id} забанен — альбом только карточкой админу")
        try:
            fwd = await context.bot.forward_message(chat_id=ADMIN_USER_ID, from_chat_id=chat_id, message_id=first_msg.message_id)
            await context.bot.send_message(
                chat_id=ADMIN_USER_ID,
                text=f"🚫 <b>ЗАБАНЕН!</b> Альбом НЕ опубликован.\nПользователь: @{username or user_id}",
                reply_to_message_id=fwd.message_id,
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("✅ Разбанить", callback_data=f"unban_{user_id:x}")]
                ]),
                parse_mode="HTML"
            )
        except Exception as e:
            print(f"❌ Ошибка карточки забаненного: {e}")
        return

    active_work = await is_user_in_work(user_id)
    if active_work:
        print(f"⏸️ Пользователь @{username or user_id} взят в работу админом. Пропускаем.")
        return

    if combined_text and is_meta_question(combined_text):
        await _route_as_question(first_msg, chat_id, user_id, username, username or "друг", combined_text, context)
        return

    image_hash = ""
    if all_media and all_media[0][0] == 'photo':
        image_hash = await compute_image_hash(all_media[0][1], context.bot) or ""
        if image_hash:
            print(f"🔖 Хеш альбома: {image_hash[:16]}...")

    recalled = await recall_category(combined_text, image_hash)
    if recalled:
        category, src = recalled
        reason = f"Память: этот альбом уже публиковался/проверялся ({src})"
        confidence = 97
        classification = {"thinking": "", "confidence": confidence}
        print(f"🧠 Память (альбом): {category} по {src}")
    else:
        classification = await classify_album(combined_text, messages, chat_id, context.bot)
        category = classification['category']
        reason = classification['reason']
        confidence = int(classification.get('confidence', 100) or 100)
        print(f"🤖 ИИ (альбом): {category} | {reason} | уверенность {confidence}%")

    phone = await extract_phone(combined_text)
    ok, dup_reason = await check_duplicate_today(
        user_id, username, phone, combined_text,
        all_media[0][1] if all_media else None, category, image_hash
    )
    if not ok:
        print(f"❌ {dup_reason}")
        try:
            await context.bot.send_message(
                chat_id=ADMIN_USER_ID,
                text=f"🚫 <b>Альбом отклонен (дубль/лимит)</b>\nПользователь: @{username or user_id}\nПричина: <i>{html_lib.escape(dup_reason)}</i>",
                parse_mode="HTML"
            )
        except Exception:
            pass
        return

    night_mode = not is_working_hours()
    has_force_media = any(mt in FORCE_REVIEW_MEDIA for mt, _ in all_media)
    if has_force_media:
        print(f"🎬 В альбоме есть видео/GIF — принудительно на ручную проверку")

    vision_failed = bool(classification.get('vision_failed')) and any(mt in ('photo', 'video', 'animation', 'video_note') for mt, _ in all_media)
    if vision_failed:
        print(f"⚠️ Vision API упали — альбом не проанализирован, только ручная проверка")

    auto_publish = category in ['SERVICE', 'SEARCH'] and confidence >= AUTO_PUBLISH_CONFIDENCE and not has_force_media and not vision_failed
    if (has_force_media or vision_failed) and category in ['SERVICE', 'SEARCH']:
        reason = f"⚠️ Медиа без анализа Vision (API упали) или видео/GIF — только ручная проверка. ИИ: {reason}"

    if auto_publish:
        try:
            message_ids = [msg.message_id for msg in messages]
            forwarded_messages = await context.bot.forward_messages(
                chat_id=TARGET_CHANNEL_ID, from_chat_id=chat_id, message_ids=message_ids
            )
            if isinstance(forwarded_messages, tuple):
                fake_forwarded = FakeMessage(forwarded_messages[0].message_id, TARGET_CHANNEL_ID)
                fwd_count = len(forwarded_messages)
            else:
                fake_forwarded = FakeMessage(forwarded_messages.message_id, TARGET_CHANNEL_ID)
                fwd_count = 1
            print(f"✅ Переслан альбом из {fwd_count} фото в канал (уверенность {confidence}%)")
            await save_post_to_db(
                first_msg, fake_forwarded, user_id, username, phone,
                combined_text, category,
                all_media[0][0] if all_media else 'text',
                all_media[0][1] if all_media else None,
                image_hash
            )
        except Exception as e:
            print(f"❌ Ошибка пересылки альбома: {e}")
            import traceback
            traceback.print_exc()
    else:
        if category not in ['SERVICE', 'SEARCH']:
            category = 'COMMERCIAL'
            reason = "Переведено в COMMERCIAL (требует проверки)"
        try:
            message_ids = [msg.message_id for msg in messages]
            forwarded_to_admin = await context.bot.forward_messages(
                chat_id=ADMIN_USER_ID, from_chat_id=chat_id, message_ids=message_ids
            )
            if isinstance(forwarded_to_admin, tuple):
                first_admin_msg_id = forwarded_to_admin[0].message_id
            else:
                first_admin_msg_id = forwarded_to_admin.message_id

            album_review_cache[str(first_admin_msg_id)] = {
                'originals': [(chat_id, msg.message_id) for msg in messages],
                'user_id': user_id, 'username': username,
                'category': category, 'text': combined_text,
                'phone': phone, 'media': all_media, 'image_hash': image_hash,
            }

            thinking_block = _fmt_thinking(classification)
            await context.bot.send_message(
                chat_id=ADMIN_USER_ID,
                text=(
                    f"⚠️ <b>Альбом требует проверки!</b> ({len(messages)} фото)\n"
                    f"Категория: <code>{category}</code>\n"
                    f"🎯 Уверенность: <b>{confidence}%</b> (порог {AUTO_PUBLISH_CONFIDENCE}%)\n"
                    f"Причина: <i>{html_lib.escape(reason)}</i>\n"
                    f"{thinking_block}"
                    f"Пользователь: @{username or user_id}\n"
                    f"{'🌙 Ночное время' if night_mode else ''}\n"
                    f"<i>🎓 Обучение и 🚫 бан — кнопки ниже.</i>"
                ),
                reply_to_message_id=first_admin_msg_id,
                reply_markup=_review_keyboard(str(first_admin_msg_id), True, user_id, chat_id, first_msg.message_id),
                parse_mode="HTML"
            )
            print(f"⚠️ Альбом отправлен админу на проверку (уверенность {confidence}%)")
        except Exception as e:
            print(f"❌ Ошибка пересылки альбома админу: {e}")
            import traceback
            traceback.print_exc()


async def process_single_message(message, user_id, username, text, media_type, file_id, context):
    if not text and not file_id:
        return

    active_work = await is_user_in_work(user_id)
    if active_work:
        print(f"⏸️ Пользователь @{username or user_id} взят в работу админом. Пропускаем.")
        return

    if text and is_meta_question(text):
        first_name = message.from_user.first_name or "друг" if message.from_user else "друг"
        await _route_as_question(message, message.chat_id, user_id, username, first_name, text, context)
        return

    image_hash = ""
    if media_type == 'photo' and file_id:
        image_hash = await compute_image_hash(file_id, context.bot) or ""
        if image_hash:
            print(f"🔖 Хеш фото: {image_hash[:16]}...")

    recalled = await recall_category(text, image_hash)
    if recalled:
        category, src = recalled
        reason = f"Память: этот пост уже публиковался/проверялся ранее ({src})"
        confidence = 97
        classification = {"thinking": "", "confidence": confidence}
        print(f"🧠 Память: {category} по {src}")
    else:
        vision_file_id = file_id if media_type == 'photo' else None
        classification = await classify_message(text, message.chat_id, bot=context.bot, file_id=vision_file_id)
        category = classification['category']
        reason = classification['reason']
        confidence = int(classification.get('confidence', 100) or 100)
        print(f"🤖 ИИ: {category} | {reason} | уверенность {confidence}%")

    phone = await extract_phone(text)
    ok, dup_reason = await check_duplicate_today(user_id, username, phone, text, file_id, category, image_hash)
    if not ok:
        print(f"❌ {dup_reason}")
        try:
            await context.bot.send_message(
                chat_id=ADMIN_USER_ID,
                text=f"🚫 <b>Пост отклонен (дубль/лимит)</b>\nПользователь: @{username or user_id}\nПричина: <i>{html_lib.escape(dup_reason)}</i>",
                parse_mode="HTML"
            )
        except Exception:
            pass
        return

    night_mode = not is_working_hours()
    force_review = media_type in FORCE_REVIEW_MEDIA
    vision_failed = bool(classification.get('vision_failed')) and media_type in ('photo', 'video', 'animation', 'video_note')
    if force_review:
        print(f"🎬 Видео/шортс/GIF — принудительно на ручную проверку")
    if vision_failed:
        print(f"⚠️ Vision API упали — фото не проанализировано, только ручная проверка")
    auto_publish = category in ['SERVICE', 'SEARCH'] and confidence >= AUTO_PUBLISH_CONFIDENCE and not force_review and not vision_failed
    if (force_review or vision_failed) and category in ['SERVICE', 'SEARCH']:
        reason = f"⚠️ Медиа без анализа Vision (API упали) или видео/GIF — только ручная проверка. ИИ: {reason}"

    if auto_publish:
        try:
            forwarded = await context.bot.forward_message(
                chat_id=TARGET_CHANNEL_ID, from_chat_id=message.chat_id, message_id=message.message_id
            )
            await save_post_to_db(
                message, forwarded, user_id, username, phone,
                text, category, media_type, file_id, image_hash
            )
            print(f"✅ Переслано в канал (уверенность {confidence}%)")
        except Exception as e:
            print(f"❌ Ошибка пересылки: {e}")
    else:
        if category not in ['SERVICE', 'SEARCH']:
            category = 'COMMERCIAL'
            reason = "Переведено в COMMERCIAL (требует проверки)"

        forwarded = await context.bot.forward_message(
            chat_id=ADMIN_USER_ID, from_chat_id=message.chat_id, message_id=message.message_id
        )

        cache_key = f"{message.chat_id}_{message.message_id}"
        single_review_cache[cache_key] = {
            'chat_id': message.chat_id, 'msg_id': message.message_id,
            'user_id': user_id, 'username': username, 'phone': phone,
            'text': text, 'media_type': media_type, 'file_id': file_id,
            'category': category, 'image_hash': image_hash,
        }

        try:
            await save_post_to_db(
                message, None, user_id, username, phone,
                text, 'PENDING', media_type, file_id, image_hash
            )
        except Exception as db_err:
            print(f"⚠️ Ошибка сохранения модерации в БД: {db_err}")

        thinking_block = _fmt_thinking(classification)
        await context.bot.send_message(
            chat_id=ADMIN_USER_ID,
            text=(
                f"⚠️ <b>Требует проверки!</b>\n"
                f"Категория: <code>{category}</code>\n"
                f"🎯 Уверенность: <b>{confidence}%</b> (порог {AUTO_PUBLISH_CONFIDENCE}%)\n"
                f"Причина: <i>{html_lib.escape(reason)}</i>\n"
                f"{thinking_block}"
                f"Пользователь: @{username or user_id}\n"
                f"{'🌙 Ночное время' if night_mode else ''}\n"
                f"<i>🎓 Обучение и 🚫 бан — кнопки ниже.</i>"
            ),
            reply_to_message_id=forwarded.message_id,
            reply_markup=_review_keyboard(cache_key, False, user_id, message.chat_id, message.message_id),
            parse_mode="HTML"
        )
        print(f"⚠️ Отправлено админу на проверку (уверенность {confidence}%)")


async def admin_review_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if query is None:
        return
    await query.answer()
    data = query.data or ""
    if not data:
        return

    # 🎓 ОБУЧЕНИЕ
    if data.startswith('teachS_') or data.startswith('teachC_'):
        cat = 'SERVICE' if data.startswith('teachS_') else 'COMMERCIAL'
        cache_key = data[len('teachS_'):] if data.startswith('teachS_') else data[len('teachC_'):]
        example_text = ''
        cached = single_review_cache.get(cache_key)
        if cached:
            example_text = cached.get('text', '')
        else:
            album_data = album_review_cache.get(cache_key)
            if album_data:
                example_text = album_data.get('text', '')
        try:
            await db(lambda: supabase.table('training_examples').insert({
                'category': cat,
                'example_text': (example_text or '[фото без текста]')[:500],
                'admin_id': query.from_user.id if query.from_user else 0,
            }).execute())
            import classifier as _clf
            _clf._TRAIN_CACHE["ts"] = 0.0
            await refresh_training_examples()
            print(f"🎓 Обучение: пример сохранён как {cat}")
            await query.answer(f"🎓 Запомнил: это {cat}. Примеры попадают в промпт ИИ.", show_alert=True)
        except Exception as e:
            print(f"❌ Ошибка обучения: {e}")
            await query.answer(f"❌ Ошибка обучения: {e}", show_alert=True)
        return

    # 🚫 БАН / РАЗБАН с кнопки
    if data.startswith('unban_') or data.startswith('ban_'):
        is_ban = data.startswith('ban_')
        uid = int(data[4:] if is_ban else data[6:], 16)
        admin_id = query.from_user.id if query.from_user else 0
        uname = ''
        for c in single_review_cache.values():
            if c.get('user_id') == uid:
                uname = c.get('username') or ''
                break
        if not uname:
            for a in album_review_cache.values():
                if a.get('user_id') == uid:
                    uname = a.get('username') or ''
                    break
        if is_ban:
            ok = await ban_user(uid, uname, admin_id, "Кнопка на карточке модерации")
            msg = f"🚫 Забанен: @{uname or uid}. Посты приходят только карточками с пометкой." if ok else "❌ Ошибка бана"
        else:
            ok = await unban_user(uid)
            msg = f"✅ Разбанен: @{uname or uid}. Посты снова обрабатываются." if ok else "❌ Ошибка разбана"
        await query.answer(msg, show_alert=True)
        try:
            base = (query.message.text if query.message else "") or ""
            mark = ("\n🚫 <b>Пользователь ЗАБАНЕН</b> — его посты приходят только такими карточками."
                    if is_ban else
                    "\n✅ <b>Пользователь РАЗБАНЕН</b> — посты снова обрабатываются.")
            await query.edit_message_text(base + mark, parse_mode="HTML")
        except Exception:
            pass
        return

    if data.startswith('album_approve_'):
        review_key = data[len('album_approve_'):]
        album_data = album_review_cache.pop(review_key, None)
        if not album_data:
            await query.edit_message_text("⚠️ Данные альбома устарели.", parse_mode="HTML")
            return
        try:
            orig_chat = album_data['originals'][0][0]
            orig_ids = [orig[1] for orig in album_data['originals']]
            forwarded = await context.bot.forward_messages(
                chat_id=TARGET_CHANNEL_ID, from_chat_id=orig_chat, message_ids=orig_ids
            )
            if isinstance(forwarded, tuple):
                fake_forwarded = FakeMessage(forwarded[0].message_id, TARGET_CHANNEL_ID)
            else:
                fake_forwarded = FakeMessage(forwarded.message_id, TARGET_CHANNEL_ID)
            await save_post_to_db(
                None, fake_forwarded, album_data['user_id'], album_data['username'],
                album_data['phone'], album_data['text'], album_data['category'],
                album_data['media'][0][0] if album_data['media'] else 'text',
                album_data['media'][0][1] if album_data['media'] else None,
                album_data.get('image_hash', '')
            )
            await query.edit_message_text(
                f"✅ <b>Альбом одобрен и опубликован!</b> ({len(album_data['originals'])} фото)",
                parse_mode="HTML"
            )
        except Exception as e:
            print(f"❌ Ошибка публикации альбома: {e}")
            await query.edit_message_text(f"❌ Ошибка: {e}")

    elif data.startswith('album_reject_'):
        review_key = data[len('album_reject_'):]
        album_data = album_review_cache.pop(review_key, None)
        if not album_data:
            await query.edit_message_text("⚠️ Данные альбома устарели.", parse_mode="HTML")
            return
        try:
            for orig_chat_id, orig_msg_id in album_data['originals']:
                try:
                    await context.bot.delete_message(chat_id=orig_chat_id, message_id=orig_msg_id)
                except Exception as e:
                    print(f"⚠️ Не удалось удалить сообщение {orig_msg_id}: {e}")
            await query.edit_message_text(
                f"❌ <b>Альбом отклонён и удалён.</b> ({len(album_data['originals'])} фото)",
                parse_mode="HTML"
            )
        except Exception as e:
            await query.edit_message_text(f"⚠️ Ошибка: {e}")

    elif data.startswith('approve_'):
        cache_key = data[len('approve_'):]
        cached = single_review_cache.pop(cache_key, None)
        if cached:
            chat_id, msg_id = cached['chat_id'], cached['msg_id']
        else:
            parts = data.split("_")
            chat_id, msg_id = int(parts[1]), int(parts[2])
        try:
            await context.bot.forward_message(chat_id=TARGET_CHANNEL_ID, from_chat_id=chat_id, message_id=msg_id)
            if cached:
                try:
                    await db(lambda c=cached: supabase.table('published_posts').update({'post_type': c.get('category', 'SERVICE')})
                             .eq('user_id', c['user_id']).eq('post_text', c['text'])
                             .eq('post_type', 'PENDING').execute())
                except Exception as db_err:
                    print(f"⚠️ Ошибка обновления БД: {db_err}")
            await query.edit_message_text("✅ <b>Одобрено и опубликовано в канале!</b>", parse_mode="HTML")
        except Exception as e:
            print(f"❌ Ошибка при одобрении: {e}")
            await query.edit_message_text(f"❌ Ошибка: {e}")

    elif data.startswith('reject_'):
        cache_key = data[len('reject_'):]
        cached = single_review_cache.pop(cache_key, None)
        if cached:
            chat_id, msg_id = cached['chat_id'], cached['msg_id']
        else:
            parts = data.split("_")
            chat_id, msg_id = int(parts[1]), int(parts[2])
        try:
            if cached:
                try:
                    await db(lambda c=cached: supabase.table('published_posts').delete()
                             .eq('user_id', c['user_id']).eq('post_text', c['text'])
                             .eq('post_type', 'PENDING').execute())
                except Exception as db_err:
                    print(f"⚠️ Ошибка удаления PENDING: {db_err}")
            await context.bot.delete_message(chat_id=chat_id, message_id=msg_id)
            await query.edit_message_text("❌ <b>Отклонено. Бот не будет считать это дублем.</b>", parse_mode="HTML")
        except Exception as e:
            print(f"⚠️ Не удалось удалить: {e}")
            await query.edit_message_text(f"⚠️ Не удалось удалить: {e}")

    elif data.startswith('work_'):
        work_parts = data.split('_')
        user_id = int(work_parts[1], 16)
        chat_id = int(work_parts[2], 16)
        msg_id = int(work_parts[3], 16)
        try:
            try:
                msg = await context.bot.get_message(chat_id=chat_id, message_id=msg_id)
                username = msg.from_user.username if msg.from_user else None
                text = msg.text or msg.caption or "[медиа]"
            except Exception:
                username, text = None, "[сообщение]"
            await add_to_moderation_queue(
                user_id=user_id, username=username, admin_id=query.from_user.id,
                chat_id=chat_id, message_id=msg_id,
                category="manual_review", reason=f"Взято в работу админом. Текст: {text[:100]}"
            )
            await query.edit_message_text(
                f"🛠 <b>Взято в работу!</b>\nПользователь @{username or user_id} заблокирован от автообработки на {WORK_LOCK_HOURS}ч.",
                parse_mode="HTML"
            )
        except Exception as e:
            print(f"❌ Ошибка при взятии в работу: {e}")
            await query.edit_message_text(f"❌ Ошибка: {e}")


async def handle_channel_post(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = getattr(update, 'channel_post', None)
    if not message:
        return
    if message.chat_id == TARGET_CHANNEL_ID:
        return
    # 🌙 Ночной режим: не удаляем и не обрабатываем ночные посты
    if not is_working_hours():
        return
    forward_origin = getattr(message, 'forward_origin', None)
    if not forward_origin:
        return
    forward_chat = getattr(forward_origin, 'chat', None)
    if forward_chat and forward_chat.id == TARGET_CHANNEL_ID:
        return
    if await is_service_message(message):
        return
    sender_user = getattr(forward_origin, 'sender_user', None)
    if not sender_user:
        return

    user_id = sender_user.id
    username = sender_user.username

    # ✅ Прямые публикации АДМИНА никогда не удаляются
    if user_id == ADMIN_USER_ID:
        return

    # 🚫 Пост забаненного удаляется из канала
    if await is_user_banned(user_id):
        try:
            await message.delete()
            print(f"🚫 [БАН] Пост забаненного @{username or user_id} удалён из канала")
        except Exception as e:
            print(f"⚠️ Не удалось удалить пост забаненного: {e}")
        return

    text, media_type, file_id = get_message_content(message)
    if not text and not file_id:
        return

    active_work = await is_user_in_work(user_id)
    if active_work:
        try:
            await message.delete()
        except Exception as e:
            print(f"⚠️ Не удалось удалить пост: {e}")
        return

    classification = await classify_message(text, message.chat_id, bot=context.bot, file_id=file_id)
    category = classification['category']
    phone = await extract_phone(text)
    ok, dup_reason = await check_duplicate_today(user_id, username, phone, text, file_id, category)
    if not ok:
        try:
            await message.delete()
        except Exception as e:
            print(f"⚠️ Не удалось удалить дубликат: {e}")
        return

    await save_post_to_db(message, message, user_id, username, phone, text, category, media_type, file_id)

    if category not in ['SERVICE', 'SEARCH']:
        try:
            await message.delete()
        except Exception as e:
            print(f"⚠️ Не удалось удалить нерелевантный пост: {e}")


# === КОМАНДЫ ===

async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_user or update.effective_user.id != ADMIN_USER_ID:
        return
    if not update.message:
        return
    await update.message.reply_text(
        "🤖 <b>Бот-админ Шабашка DNR активен.</b>\n\n"
        "Команды:\n"
        "/learn — обновить базу знаний канала\n"
        "/stats — статистика\n"
        "/queue — объявления, взятые в работу\n"
        "/ban @username — забанить подписчика\n"
        "/unban @username — разбанить\n"
        "/banlist — список забаненных\n"
        "/help — помощь",
        parse_mode="HTML"
    )


async def learn_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_user or update.effective_user.id != ADMIN_USER_ID:
        return
    if not update.message:
        return
    msg = await update.message.reply_text("🤖 Начинаю изучение канала и правил (это займёт ~20 секунд)...")
    knowledge = await learn_channel_knowledge(context.bot, SOURCE_CHAT_ID)
    await msg.edit_text(f"✅ <b>База знаний обновлена!</b>\n\n<i>{knowledge[:800]}...</i>", parse_mode="HTML")


async def ban_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_user or update.effective_user.id != ADMIN_USER_ID:
        return
    if not update.message:
        return
    arg = (context.args or [''])[0]
    user_id, username = await _resolve_user_id(context, arg)
    if not user_id:
        await update.message.reply_text(f"❌ Не нашёл пользователя {arg}. Формат: /ban @username")
        return
    ok = await ban_user(user_id, username or '', update.effective_user.id, f"Команда /ban {arg}")
    await update.message.reply_text(
        f"🚫 <b>Забанен!</b>\nПользователь: @{username or user_id} (id {user_id})\n"
        f"Бот НЕ публикует его посты в канал; вам приходят только карточки с пометкой «ЗАБАНЕН»."
        if ok else "❌ Ошибка бана",
        parse_mode="HTML"
    )


async def unban_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_user or update.effective_user.id != ADMIN_USER_ID:
        return
    if not update.message:
        return
    arg = (context.args or [''])[0]
    user_id, username = await _resolve_user_id(context, arg)
    if not user_id:
        await update.message.reply_text(f"❌ Не нашёл пользователя {arg}. Формат: /unban @username")
        return
    ok = await unban_user(user_id)
    await update.message.reply_text(
        f"✅ <b>Разбанен!</b>\nПользователь: @{username or user_id} (id {user_id})\nПосты снова обрабатываются."
        if ok else "❌ Ошибка разбана",
        parse_mode="HTML"
    )


async def banlist_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_user or update.effective_user.id != ADMIN_USER_ID:
        return
    if not update.message:
        return
    try:
        r = await db(lambda: supabase.table('banned_users').select('user_id, username, reason, created_at')
                     .order('created_at', desc=True).limit(50).execute())
        if not r.data:
            await update.message.reply_text("📭 Бан-лист пуст.")
            return
        text = "🚫 <b>Забаненные подписчики:</b>\n\n"
        for item in r.data:
            text += f"• @{item.get('username') or item['user_id']} (id {item['user_id']})\n  <i>{(item.get('reason') or '')[:60]}</i>\n\n"
        await update.message.reply_text(text, parse_mode="HTML")
    except Exception as e:
        await update.message.reply_text(f"❌ Ошибка: {e}")


async def queue_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_user or update.effective_user.id != ADMIN_USER_ID:
        return
    if not update.message:
        return
    try:
        now_msk = datetime.now(MSK)
        result = await db(lambda: supabase.table('moderation_queue').select('*')
                          .eq('status', 'in_progress')
                          .gt('expires_at', now_msk.isoformat())
                          .order('created_at', desc=True).limit(20).execute())
        if not result.data:
            await update.message.reply_text("📭 Нет активных объявлений в работе.")
            return
        text = "🛠 <b>Объявления, взятые в работу:</b>\n\n"
        for item in result.data:
            username = item.get('username') or item.get('user_id')
            expires = datetime.fromisoformat(item['expires_at'].replace('Z', '+00:00'))
            hours_left = int((expires - now_msk).total_seconds() / 3600)
            text += f"• @{username} — осталось {hours_left}ч\n  <i>{item.get('reason', '')[:80]}</i>\n\n"
        await update.message.reply_text(text, parse_mode="HTML")
    except Exception as e:
        await update.message.reply_text(f"❌ Ошибка: {e}")


async def stats_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_user or update.effective_user.id != ADMIN_USER_ID:
        return
    if not update.message:
        return
    try:
        now_msk = datetime.now(MSK)
        today_start = MSK.localize(datetime.combine(now_msk.date(), datetime.min.time()))
        total = await db(lambda: supabase.table('published_posts').select('id', count='exact').execute())
        today_posts = await db(lambda: supabase.table('published_posts').select('id', count='exact')
                               .gte('published_at', today_start.isoformat())
                               .lte('published_at', now_msk.isoformat()).execute())
        in_progress = await db(lambda: supabase.table('moderation_queue').select('id', count='exact')
                               .eq('status', 'in_progress')
                               .gt('expires_at', now_msk.isoformat()).execute())
        banned = await db(lambda: supabase.table('banned_users').select('id', count='exact').execute())
        await update.message.reply_text(
            f"📊 <b>Статистика:</b>\n\n"
            f"Всего постов: {getattr(total, 'count', 0) or 0}\n"
            f"Сегодня: {getattr(today_posts, 'count', 0) or 0}\n"
            f"Взято в работу: {getattr(in_progress, 'count', 0) or 0}\n"
            f"В бане: {getattr(banned, 'count', 0) or 0}",
            parse_mode="HTML"
        )
    except Exception as e:
        await update.message.reply_text(f"❌ Ошибка: {e}")


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_user or update.effective_user.id != ADMIN_USER_ID:
        return
    if not update.message:
        return
    await update.message.reply_text(
        "🤖 <b>Бот-админ Шабашка DNR</b>\n\n"
        "<b>Команды:</b>\n"
        "/learn — обновить базу знаний канала\n"
        "/stats — статистика (всего / сегодня / в работе / в бане)\n"
        "/queue — объявления, взятые в работу\n"
        "/ban @username или /ban ID — забанить\n"
        "/unban @username или /unban ID — разбанить\n"
        "/banlist — список забаненных\n"
        "/help — эта справка\n\n"
        "<b>Кнопки карточек:</b> ✅ Опубликовать / ❌ Отклонить / "
        "🎓 Обучение (УСЛУГА/КОММЕРЦИЯ) / 🚫 Забанить / 🛠 Беру в работу",
        parse_mode="HTML"
    )


# === ЗАПУСК ===

async def post_init(application):
    # ✅ Регистрируем меню команд в Telegram
    try:
        await application.bot.set_my_commands([
            ("start", "Приветствие"),
            ("learn", "Обновить базу знаний канала"),
            ("stats", "Статистика"),
            ("queue", "Объявления, взятые в работу"),
            ("ban", "Забанить: /ban @username"),
            ("unban", "Разбанить: /unban @username"),
            ("banlist", "Список забаненных"),
            ("help", "Помощь"),
        ])
        print("✅ Меню команд зарегистрировано в Telegram")
    except Exception as e:
        print(f"⚠️ Не удалось зарегистрировать команды: {e}")

    print("🚀 Бот запущен. Запускаю автоматическое изучение канала...")
    await learn_channel_knowledge(application.bot, SOURCE_CHAT_ID)
    print("✅ База знаний сформирована!")


async def cleanup_job(context):
    print("🧹 Почасовая очистка: начало")
    await cleanup_expired_queue()
    cleanup_stale_albums()
    print("🧹 Почасовая очистка: завершено")

async def keep_alive_job(context):
    """Пинг собственного публичного URL: не даёт Render усыпить инстанс."""
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            r = await client.get(f"{URL}/keepalive")
        print(f"🔄 Keep-alive ping: HTTP {r.status_code} (404 — это норма, главное трафик)")
    except Exception as e:
        print(f"⚠️ Keep-alive ping: {e}")    


async def heartbeat_job(context):
    print(f"💓 Сердцебиение: бот жив, event loop свободен ({datetime.now(MSK).strftime('%d %H:%M:%S')})")


async def train_refresh_job(context):
    await refresh_training_examples()


def main():
    application = Application.builder()\
        .token(BOT_TOKEN)\
        .post_init(post_init)\
        .concurrent_updates(True)\
        .build()

    application.add_handler(CommandHandler("start", start_command))
    application.add_handler(CommandHandler("learn", learn_command))
    application.add_handler(CommandHandler("stats", stats_command))
    application.add_handler(CommandHandler("queue", queue_command))
    application.add_handler(CommandHandler("ban", ban_command))
    application.add_handler(CommandHandler("unban", unban_command))
    application.add_handler(CommandHandler("banlist", banlist_command))
    application.add_handler(CommandHandler("help", help_command))

    application.add_handler(CallbackQueryHandler(
        admin_review_callback,
        pattern=r"^(approve|reject|work|album_approve|album_reject|teachS|teachC|ban|unban)_.+$"
    ))
    application.add_handler(MessageHandler(filters.ALL & ~filters.COMMAND, handle_message))
    application.add_handler(TypeHandler(Update, handle_channel_post))

    if application.job_queue:
        # 07:07 — бот просыпается
        application.job_queue.run_daily(
            lambda ctx: notify_schedule_change(ctx.bot, ADMIN_USER_ID, True),
            time=dt_time(hour=7, minute=7)
        )
        # 23:46 — бот уходит спать
        application.job_queue.run_daily(
            lambda ctx: notify_schedule_change(ctx.bot, ADMIN_USER_ID, False),
            time=dt_time(hour=23, minute=46)
        )
        # Почасовая очистка
        application.job_queue.run_repeating(cleanup_job, interval=3600, first=10)
        # Heartbeat каждые 5 минут (для диагностики)
        application.job_queue.run_repeating(heartbeat_job, interval=300, first=60)
        # Обновление кэша примеров обучения каждые 10 минут
        application.job_queue.run_repeating(train_refresh_job, interval=600, first=15)
        # Пинг каждые 5 минут — инстанс Render не засыпает
        application.job_queue.run_repeating(keep_alive_job, interval=300, first=120)

    print("✅ Бот готов к работе. Запускаю webhook...")
    print(f"📥 SOURCE_CHAT_ID (группа): {SOURCE_CHAT_ID}")
    print(f"📤 TARGET_CHANNEL_ID (канал): {TARGET_CHANNEL_ID}")
    print(f"💬 MESSAGE_CHANNEL_ID (ЛС канала): {MESSAGE_CHANNEL_ID}")
    print(f"⏱ Задержка: {DELAY_SECONDS} сек | 🎯 Порог: {AUTO_PUBLISH_CONFIDENCE}%")

    application.run_webhook(
        listen="0.0.0.0",
        port=PORT,
        url_path=BOT_TOKEN,
        webhook_url=f"{URL}/{BOT_TOKEN}",
        allowed_updates=[
            "message", "edited_message",
            "channel_post", "edited_channel_post",
            "callback_query"
        ],
    )


if __name__ == '__main__':
    main()