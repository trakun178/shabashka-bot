import os
import re
import asyncio
from datetime import datetime, date, timedelta, time as dt_time
from dotenv import load_dotenv
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application, CommandHandler, MessageHandler, filters, 
    ContextTypes, CallbackQueryHandler
)
from supabase import create_client
from pytz import timezone as pytz_timezone

# Импорт наших модулей
from knowledge import learn_channel_knowledge, get_channel_knowledge
from classifier import classify_message
from schedule import is_working_hours, notify_schedule_change, MOSCOW_TZ

load_dotenv()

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

if not all([BOT_TOKEN, SUPABASE_URL, SUPABASE_KEY, GROQ_API_KEY, ADMIN_USER_ID]):
    raise ValueError("❌ Не все переменные окружения установлены! Проверьте .env")

supabase = create_client(SUPABASE_URL, SUPABASE_KEY)

PHONE_PATTERN = re.compile(r'(\+?3?8?\s?[\(]?\d{3}[\)]?\s?\d{3}[\s\-]?\d{2}[\s\-]?\d{2})')

ADMIN_KEYWORDS = [
    'заблокирован', 'забанен', 'бан', 'предупреждение', 'варн',
    'приветств', 'добро пожаловать', 'правила', 'админ',
    'мут', 'тишина', 'ограничение', 'удалено'
]

WORK_LOCK_HOURS = 24

# Хранилище для группировки альбомов (фото)
album_cache = {}


# === ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ ===

async def is_service_message(message) -> bool:
    try:
        if any([
            getattr(message, 'new_chat_members', None),
            getattr(message, 'left_chat_member', None),
            getattr(message, 'new_chat_title', None),
            getattr(message, 'new_chat_photo', None),
            getattr(message, 'delete_chat_photo', None),
            getattr(message, 'pinned_message', None),
            getattr(message, 'voice_chat_started', None),
            getattr(message, 'voice_chat_ended', None),
            getattr(message, 'voice_chat_members_invited', None),
            getattr(message, 'group_chat_created', None),
            getattr(message, 'supergroup_chat_created', None),
            getattr(message, 'migrate_from_chat_id', None),
            getattr(message, 'migrate_to_chat_id', None),
            getattr(message, 'successful_payment', None),
            getattr(message, 'invoice', None)
        ]):
            return True
        
        text = (message.text or message.caption or "").lower()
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
    return match.group(1) if match else ""


async def check_duplicate_today(user_id: int, username: str, phone: str, text: str, file_id: str = None) -> tuple:
    today = date.today()
    today_start = datetime.combine(today, datetime.min.time())
    now = datetime.now()
    
    try:
        if file_id:
            dup_media = supabase.table('published_posts').select('id')\
                .eq('file_id', file_id)\
                .gte('published_at', today_start.isoformat())\
                .lte('published_at', now.isoformat())\
                .execute()
            if dup_media.data:
                return (False, "Дубликат медиа (уже было сегодня)")
        
        if text and len(text.strip()) > 10:
            dup_text = supabase.table('published_posts').select('id')\
                .eq('post_text', text)\
                .gte('published_at', today_start.isoformat())\
                .lte('published_at', now.isoformat())\
                .execute()
            if dup_text.data:
                return (False, "Дубликат текста")
        
        if phone:
            dup_phone = supabase.table('published_posts').select('id')\
                .eq('phone', phone)\
                .gte('published_at', today_start.isoformat())\
                .lte('published_at', now.isoformat())\
                .execute()
            if dup_phone.data:
                return (False, "Дубликат по телефону")
        
        service_posts = supabase.table('published_posts').select('id')\
            .eq('user_id', user_id)\
            .eq('post_type', 'SERVICE')\
            .gte('published_at', today_start.isoformat())\
            .lte('published_at', now.isoformat())\
            .execute()
        if service_posts.data and len(service_posts.data) >= 1:
            return (False, "Лимит: 1 услуга в день")
    except Exception as e:
        print(f"❌ Ошибка проверки дублей: {e}")
        return (True, "OK")
    
    return (True, "OK")


async def check_banned(text: str) -> tuple:
    if not text:
        return (True, "OK")
    try:
        banned = supabase.table('banned_content').select('keyword', 'content_type').execute()
        for item in (banned.data or []):
            if item['keyword'].lower() in text.lower():
                return (False, f"Запрещено: {item['content_type']} - {item['keyword']}")
    except Exception as e:
        print(f"Ошибка проверки banned: {e}")
    return (True, "OK")


async def is_user_in_work(user_id: int) -> dict | None:
    try:
        now = datetime.now()
        result = supabase.table('moderation_queue').select('*')\
            .eq('user_id', user_id)\
            .eq('status', 'in_progress')\
            .gt('expires_at', now.isoformat())\
            .order('created_at', desc=True)\
            .limit(1)\
            .execute()
        
        if result.data:
            return result.data[0]
    except Exception as e:
        print(f"❌ Ошибка проверки moderation_queue: {e}")
    return None


async def add_to_moderation_queue(user_id: int, username: str, admin_id: int, 
                                   chat_id: int, message_id: int, 
                                   category: str, reason: str):
    try:
        expires_at = datetime.now() + timedelta(hours=WORK_LOCK_HOURS)
        supabase.table('moderation_queue').insert({
            'user_id': user_id,
            'username': username,
            'admin_id': admin_id,
            'chat_id': chat_id,
            'message_id': message_id,
            'category': category,
            'reason': reason,
            'status': 'in_progress',
            'expires_at': expires_at.isoformat()
        }).execute()
    except Exception as e:
        print(f"❌ Ошибка добавления в moderation_queue: {e}")


async def cleanup_expired_queue():
    try:
        now = datetime.now()
        supabase.table('moderation_queue').update({'status': 'expired'})\
            .eq('status', 'in_progress')\
            .lt('expires_at', now.isoformat())\
            .execute()
    except Exception as e:
        print(f"❌ Ошибка очистки очереди: {e}")


# === ОБРАБОТЧИКИ СООБЩЕНИЙ ===

async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Обработка сообщений из группы ИЛИ личных сообщений каналу"""
    message = update.message
    if not message:
        return
    
    chat_id = message.chat_id
    
    # 1. Разрешаем сообщения ТОЛЬКО из исходной группы ИЛИ прямые сообщения каналу
    if chat_id != SOURCE_CHAT_ID and chat_id != TARGET_CHANNEL_ID:
        return
    
    # 2. ИГНОРИРУЕМ, если сообщение отправлено ОТ ИМЕНИ канала (пост канала в группе)
    if getattr(message, 'sender_chat', None) and message.sender_chat.id == TARGET_CHANNEL_ID:
        print("🔄 Игнорируем сообщение, опубликованное от имени канала")
        return
        
    # 3. ИГНОРИРУЕМ пересланные сообщения в исходной группе (защита от репостов и круговорота)
    # Используем getattr для совместимости с PTB 21.x (forward_origin вместо forward_from_chat)
    if chat_id == SOURCE_CHAT_ID and getattr(message, 'forward_origin', None):
        print("🔄 Игнорируем пересланное сообщение в группе")
        return
    
    # Игнорируем служебные сообщения
    if await is_service_message(message):
        return
    
    user = message.from_user
    if not user:
        return

    user_id = user.id
    username = user.username
    text, media_type, file_id = get_message_content(message)
    
    if not text and not file_id:
        return
    
    # 4. ПРОВЕРКА НА АЛЬБОМ (группировка нескольких фото)
    media_group_id = getattr(message, 'media_group_id', None)
    
    if media_group_id:
        if media_group_id not in album_cache:
            album_cache[media_group_id] = {
                'messages': [],
                'timer': None
            }
        
        album_cache[media_group_id]['messages'].append(message)
        
        if album_cache[media_group_id]['timer']:
            album_cache[media_group_id]['timer'].cancel()
        
        async def process_album():
            await handle_album(chat_id, album_cache[media_group_id]['messages'], context)
            if media_group_id in album_cache:
                del album_cache[media_group_id]
        
        album_cache[media_group_id]['timer'] = asyncio.create_task(asyncio.sleep(2))
        asyncio.create_task(process_album())
        return
    
    # Обычное сообщение (не альбом)
    await process_single_message(message, user_id, username, text, media_type, file_id, context)


async def handle_album(chat_id, messages, context):
    """Обработка альбома (несколько фото/видео в одном сообщении)"""
    if not messages:
        return
    
    first_msg = messages[0]
    user = first_msg.from_user
    user_id = user.id if user else 0
    username = user.username if user else None
    
    all_media = []
    combined_text = ""
    
    for msg in messages:
        text, media_type, file_id = get_message_content(msg)
        if file_id:
            all_media.append((media_type, file_id))
        if text:
            combined_text += text + "\n"
    
    main_media_type = all_media[0][0] if all_media else 'text'
    main_file_id = all_media[0][1] if all_media else None
    
    await process_single_message(first_msg, user_id, username, combined_text, main_media_type, main_file_id, context)


async def process_single_message(message, user_id, username, text, media_type, file_id, context):
    """Обработка одного сообщения или собранного альбома"""
    if not text and not file_id:
        return
    
    active_work = await is_user_in_work(user_id)
    if active_work:
        print(f"⏸️ Пользователь @{username or user_id} взят в работу админом. Пропускаем.")
        return
    
    classification = await classify_message(text, message.chat_id)
    category = classification['category']
    reason = classification['reason']
    print(f"🤖 ИИ: {category} | {reason}")
    
    ok, ban_reason = await check_banned(text)
    if not ok:
        print(f"❌ {ban_reason}")
        return
    
    phone = await extract_phone(text)
    ok, dup_reason = await check_duplicate_today(user_id, username, phone, text, file_id)
    if not ok:
        print(f"❌ {dup_reason}")
        return
    
    night_mode = not is_working_hours()
    
    if category in ['SERVICE', 'SEARCH']:
        try:
            forwarded = await message.forward(chat_id=TARGET_CHANNEL_ID)
            supabase.table('published_posts').insert({
                'message_id': forwarded.message_id,
                'chat_id': message.chat_id,
                'user_id': user_id,
                'username': (username or '').lower(),
                'phone': phone,
                'post_text': text,
                'post_type': category,
                'media_type': media_type,
                'file_id': file_id
            }).execute()
            print("✅ Переслано в канал")
        except Exception as e:
            print(f"❌ Ошибка пересылки: {e}")
            
    else:
        keyboard = [
            [
                InlineKeyboardButton("✅ Опубликовать", callback_data=f"approve_{message.chat_id}_{message.message_id}"),
                InlineKeyboardButton("❌ Отклонить", callback_data=f"reject_{message.chat_id}_{message.message_id}")
            ],
            [
                InlineKeyboardButton("🛠 Беру в работу", callback_data=f"work_{user_id}_{message.chat_id}_{message.message_id}")
            ]
        ]
        reply_markup = InlineKeyboardMarkup(keyboard)
        
        forwarded = await message.forward(chat_id=ADMIN_USER_ID)
        
        await context.bot.send_message(
            chat_id=ADMIN_USER_ID,
            text=(
                f"⚠️ <b>Требует проверки!</b>\n"
                f"Категория: <code>{category}</code>\n"
                f"Причина ИИ: <i>{reason}</i>\n"
                f"Пользователь: @{username or user_id}\n"
                f"{'🌙 Ночное время' if night_mode else ''}"
            ),
            reply_to_message_id=forwarded.message_id,
            reply_markup=reply_markup,
            parse_mode="HTML"
        )
        print("⚠️ Отправлено админу на проверку")


async def admin_review_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    
    parts = query.data.split('_')
    action = parts[0]
    
    if action == 'approve':
        _, chat_id_str, msg_id_str = parts
        chat_id = int(chat_id_str)
        msg_id = int(msg_id_str)
        try:
            msg = await context.bot.get_message(chat_id=chat_id, message_id=msg_id)
            await msg.forward(chat_id=TARGET_CHANNEL_ID)
            await query.edit_message_text("✅ <b>Одобрено и переслано в канал!</b>", parse_mode="HTML")
            print("✅ Админ одобрил и переслал")
        except Exception as e:
            await query.edit_message_text(f"❌ Ошибка: {e}")
            
    elif action == 'reject':
        _, chat_id_str, msg_id_str = parts
        chat_id = int(chat_id_str)
        msg_id = int(msg_id_str)
        try:
            await context.bot.delete_message(chat_id=chat_id, message_id=msg_id)
            await query.edit_message_text("❌ <b>Отклонено и удалено из чата.</b>", parse_mode="HTML")
            print("❌ Админ отклонил и удалил")
        except Exception as e:
            await query.edit_message_text(f"⚠️ Не удалось удалить: {e}")
            
    elif action == 'work':
        _, user_id_str, chat_id_str, msg_id_str = parts
        user_id = int(user_id_str)
        chat_id = int(chat_id_str)
        msg_id = int(msg_id_str)
        
        try:
            try:
                msg = await context.bot.get_message(chat_id=chat_id, message_id=msg_id)
                username = msg.from_user.username if msg.from_user else None
                text = msg.text or msg.caption or "[медиа]"
            except:
                username = None
                text = "[сообщение]"
            
            await add_to_moderation_queue(
                user_id=user_id,
                username=username,
                admin_id=query.from_user.id,
                chat_id=chat_id,
                message_id=msg_id,
                category="manual_review",
                reason=f"Взято в работу админом. Текст: {text[:100]}"
            )
            
            await query.edit_message_text(
                f"🛠 <b>Взято в работу!</b>\n"
                f"Пользователь @{username or user_id} заблокирован от автообработки на {WORK_LOCK_HOURS}ч.\n"
                f"Если он пришлёт снова через {WORK_LOCK_HOURS}ч — бот обработает заново.",
                parse_mode="HTML"
            )
            print(f"🛠 Админ взял пользователя {user_id} в работу")
        except Exception as e:
            await query.edit_message_text(f"❌ Ошибка: {e}")


async def handle_channel_post(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Обработка постов, опубликованных самим каналом"""
    message = update.channel_post
    if not message:
        return
    
    # Игнорируем посты из нашего целевого канала, чтобы не было круговорота
    if message.chat_id == TARGET_CHANNEL_ID:
        return
    
    # Безопасная проверка пересылки для PTB 21.x
    forward_origin = getattr(message, 'forward_origin', None)
    if not forward_origin:
        return
    
    if await is_service_message(message):
        return
    
    # Извлекаем данные пользователя из forward_origin (PTB 21.x)
    sender_user = getattr(forward_origin, 'sender_user', None)
    if not sender_user:
        return
        
    user_id = sender_user.id
    username = sender_user.username
    text, media_type, file_id = get_message_content(message)
    
    if not text and not file_id:
        return
    
    active_work = await is_user_in_work(user_id)
    if active_work:
        try: await message.delete()
        except: pass
        return
    
    classification = await classify_message(text, message.chat_id)
    category = classification['category']
    
    ok, ban_reason = await check_banned(text)
    if not ok:
        try: await message.delete()
        except: pass
        return
    
    phone = await extract_phone(text)
    ok, dup_reason = await check_duplicate_today(user_id, username, phone, text, file_id)
    if not ok:
        try: await message.delete()
        except: pass
        return
    
    if category in ['SERVICE', 'SEARCH']:
        supabase.table('published_posts').insert({
            'message_id': message.message_id,
            'chat_id': message.chat_id,
            'user_id': user_id,
            'username': (username or '').lower(),
            'phone': phone,
            'post_text': text,
            'post_type': category,
            'media_type': media_type,
            'file_id': file_id
        }).execute()
    else:
        try: await message.delete()
        except: pass


# === КОМАНДЫ ===

async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_USER_ID:
        return
    await update.message.reply_text(
        "🤖 <b>Бот-админ Шабашка DNR активен.</b>\n\n"
        "Команды:\n"
        "/learn — обновить базу знаний канала\n"
        "/stats — статистика\n"
        "/queue — объявления, взятые в работу\n"
        "/help — помощь",
        parse_mode="HTML"
    )


async def learn_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_USER_ID:
        return
    
    msg = await update.message.reply_text("🤖 Начинаю изучение канала и правил (это займёт ~20 секунд)...")
    knowledge = await learn_channel_knowledge(context.bot, SOURCE_CHAT_ID)
    
    await msg.edit_text(
        f"✅ <b>База знаний обновлена!</b>\n\n<i>{knowledge[:800]}...</i>",
        parse_mode="HTML"
    )


async def queue_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_USER_ID:
        return
    
    try:
        now = datetime.now()
        result = supabase.table('moderation_queue').select('*')\
            .eq('status', 'in_progress')\
            .gt('expires_at', now.isoformat())\
            .order('created_at', desc=True)\
            .limit(20)\
            .execute()
        
        if not result.data:
            await update.message.reply_text("📭 Нет активных объявлений в работе.")
            return
        
        text = "🛠 <b>Объявления, взятые в работу:</b>\n\n"
        for item in result.data:
            username = item.get('username') or item.get('user_id')
            created = datetime.fromisoformat(item['created_at'].replace('Z', '+00:00'))
            expires = datetime.fromisoformat(item['expires_at'].replace('Z', '+00:00'))
            hours_left = int((expires - now).total_seconds() / 3600)
            
            text += f"• @{username} — осталось {hours_left}ч\n"
            text += f"  <i>{item.get('reason', '')[:80]}</i>\n\n"
        
        await update.message.reply_text(text, parse_mode="HTML")
    except Exception as e:
        await update.message.reply_text(f"❌ Ошибка: {e}")


async def stats_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_USER_ID:
        return
    try:
        today = date.today()
        today_start = datetime.combine(today, datetime.min.time())
        now = datetime.now()
        
        total = supabase.table('published_posts').select('id', count='exact').execute()
        today_posts = supabase.table('published_posts').select('id', count='exact')\
            .gte('published_at', today_start.isoformat())\
            .lte('published_at', now.isoformat())\
            .execute()
        
        in_progress = supabase.table('moderation_queue').select('id', count='exact')\
            .eq('status', 'in_progress')\
            .gt('expires_at', now.isoformat())\
            .execute()
        
        total_count = getattr(total, 'count', 0) or 0
        today_count = getattr(today_posts, 'count', 0) or 0
        queue_count = getattr(in_progress, 'count', 0) or 0
        
        await update.message.reply_text(
            f"📊 <b>Статистика:</b>\n\n"
            f"Всего постов: {total_count}\n"
            f"Сегодня: {today_count}\n"
            f"Взято в работу: {queue_count}",
            parse_mode="HTML"
        )
    except Exception as e:
        await update.message.reply_text(f"❌ Ошибка: {e}")


# === ЗАПУСК ===

async def post_init(application):
    print("🚀 Бот запущен. Запускаю автоматическое изучение канала...")
    await learn_channel_knowledge(application.bot, SOURCE_CHAT_ID)
    print("✅ База знаний сформирована!")


async def cleanup_job(context):
    await cleanup_expired_queue()


def main():
    application = Application.builder().token(BOT_TOKEN).post_init(post_init).build()
    
    application.add_handler(CommandHandler("start", start_command))
    application.add_handler(CommandHandler("learn", learn_command))
    application.add_handler(CommandHandler("stats", stats_command))
    application.add_handler(CommandHandler("queue", queue_command))
    
    application.add_handler(CallbackQueryHandler(admin_review_callback, pattern=r"^(approve|reject|work)_\d+(_\d+_\d+)?$"))
    
    # Обрабатываем сообщения из группы и личные сообщения каналу
    application.add_handler(MessageHandler(filters.ALL & ~filters.COMMAND, handle_message))
    
    # Обрабатываем посты самого канала
    application.add_handler(MessageHandler(filters.ALL & ~filters.COMMAND, handle_channel_post))
    
    application.job_queue.run_daily(
        lambda ctx: notify_schedule_change(ctx.bot, ADMIN_USER_ID, True),
        time=dt_time(hour=4, minute=7)
    )
    application.job_queue.run_daily(
        lambda ctx: notify_schedule_change(ctx.bot, ADMIN_USER_ID, False),
        time=dt_time(hour=20, minute=46)
    )
    
    application.job_queue.run_repeating(cleanup_job, interval=3600, first=10)
    
    print("✅ Бот готов к работе. Запускаю webhook...")
    print(f"📥 SOURCE_CHAT_ID (группа): {SOURCE_CHAT_ID}")
    print(f"📤 TARGET_CHANNEL_ID (канал): {TARGET_CHANNEL_ID}")
    
    application.run_webhook(
        listen="0.0.0.0",
        port=PORT,
        url_path=BOT_TOKEN,
        webhook_url=f"{URL}/{BOT_TOKEN}"
    )


if __name__ == '__main__':
    main()