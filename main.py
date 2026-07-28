import os
import re
import json
from datetime import datetime, timedelta
from dotenv import load_dotenv
from telegram import Update
from telegram.ext import Application, CommandHandler, MessageHandler, filters, ContextTypes
from supabase import create_client
from groq import Groq

# Загружаем .env
load_dotenv()

# Получаем переменные окружения (всегда str, никогда None)
BOT_TOKEN: str = str(os.getenv('BOT_TOKEN', ''))
SUPABASE_URL: str = str(os.getenv('SUPABASE_URL', ''))
SUPABASE_KEY: str = str(os.getenv('SUPABASE_KEY', ''))
GROQ_API_KEY: str = str(os.getenv('GROQ_API_KEY', ''))
SOURCE_CHAT_ID: int = int(os.getenv('SOURCE_CHAT_ID', '0'))
TARGET_CHANNEL_ID: int = int(os.getenv('TARGET_CHANNEL_ID', '0'))

# Проверка
if not BOT_TOKEN or not SUPABASE_URL or not SUPABASE_KEY or not GROQ_API_KEY:
    raise ValueError("❌ Не все переменные окружения установлены! Проверьте .env файл")

# Инициализация клиентов
supabase = create_client(SUPABASE_URL, SUPABASE_KEY)
groq_client = Groq(api_key=GROQ_API_KEY)

# Паттерн для поиска телефонов
PHONE_PATTERN = re.compile(r'(\+?3?8?\s?[\(]?\d{3}[\)]?\s?\d{3}[\s\-]?\d{2}[\s\-]?\d{2})')

# Ключевые слова служебных сообщений админов
ADMIN_KEYWORDS = [
    'заблокирован', 'забанен', 'бан', 'предупреждение', 'варн',
    'приветств', 'добро пожаловать', 'правила', 'админ',
    'мут', 'тишина', 'ограничение', 'удалено', 'сообщение удалено'
]


async def is_service_message(message) -> bool:
    """Проверяем, является ли сообщение служебным"""
    try:
        # Системные события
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
        
        # Служебные сообщения админов по ключевым словам
        text = (message.text or "").lower()
        for kw in ADMIN_KEYWORDS:
            if kw in text:
                return True
    except Exception as e:
        print(f"Ошибка проверки служебного: {e}")
    
    return False


async def classify_post(text: str) -> dict:
    """Классификация поста через Groq ИИ"""
    if not text:
        return {"type": "OTHER", "reason": "Пустой текст", "has_phone": False, "has_links": False}
    
    prompt = f"""Ты модератор Telegram-канала "Шабашка DNR" (Донецк, Макеевка).
Канал о работе, услугах, поиске мастеров.

Классифицируй пост на ОДНУ из категорий:
1. SERVICE - Мастер/специалист предлагает свои услуги
   Примеры: "Ремонт квартир", "Маникюр на дому", "Грузоперевозки"

2. SEARCH - Кто-то ищет мастера/работника/услугу
   Примеры: "Ищу сантехника", "Нужен электрик", "Требуется уборщица"

3. COMMERCIAL - Коммерческая реклама, продажа товаров, ссылки на каналы/сайты
   Примеры: "Купите наш товар", "Подпишись на канал", "https://..."

4. OTHER - Не относится к работе/услугам

Текст поста:
{text[:500]}

Ответь ТОЛЬКО в формате JSON:
{{"type": "SERVICE|SEARCH|COMMERCIAL|OTHER", "reason": "краткое объяснение", "has_phone": true/false, "has_links": true/false}}"""

    try:
        response = groq_client.chat.completions.create(
            model="llama-3.3-70b-versatile",
            messages=[{"role": "user", "content": prompt}],
            temperature=0.1,
            max_tokens=200
        )
        
        result = response.choices[0].message.content.strip()
        if "```json" in result:
            result = result.split("```json")[1].split("```")[0].strip()
        elif "```" in result:
            result = result.split("```")[1].split("```")[0].strip()
        
        return json.loads(result)
    
    except Exception as e:
        print(f"Ошибка классификации ИИ: {e}")
        return {"type": "OTHER", "reason": "Ошибка ИИ", "has_phone": False, "has_links": False}


async def extract_phone(text: str) -> str:
    """Извлекаем телефон из текста"""
    match = PHONE_PATTERN.search(text)
    return match.group(1) if match else ""


async def check_duplicate(user_id: int, username: str, phone: str, text: str) -> tuple:
    """Проверяем дубли и лимиты"""
    today = datetime.now().date()
    tomorrow = today + timedelta(days=1)
    
    try:
        # Дубликат по тексту
        dup = supabase.table('published_posts').select('id')\
            .eq('post_text', text)\
            .gte('published_at', today.isoformat())\
            .lt('published_at', tomorrow.isoformat())\
            .execute()
        if dup.data:
            return (False, "Дубликат поста (уже публиковался сегодня)")
        
        # Дубликат по телефону
        if phone:
            dup = supabase.table('published_posts').select('id')\
                .eq('phone', phone)\
                .gte('published_at', today.isoformat())\
                .lt('published_at', tomorrow.isoformat())\
                .execute()
            if dup.data:
                return (False, "Дубликат по номеру телефона")
        
        # Дубликат по username
        if username:
            dup = supabase.table('published_posts').select('id')\
                .eq('username', username.lower())\
                .gte('published_at', today.isoformat())\
                .lt('published_at', tomorrow.isoformat())\
                .execute()
            if dup.data:
                return (False, "Дубликат по имени пользователя")
    except Exception as e:
        print(f"Ошибка проверки дублей: {e}")
    
    return (True, "OK")


async def check_banned(text: str) -> tuple:
    """Проверяем на запрещённый контент"""
    try:
        banned = supabase.table('banned_content').select('keyword', 'content_type').execute()
        for item in (banned.data or []):
            if item['keyword'].lower() in text.lower():
                return (False, f"Запрещено: {item['content_type']} - {item['keyword']}")
    except Exception as e:
        print(f"Ошибка проверки banned: {e}")
    
    return (True, "OK")


async def save_to_db(message_id: int, chat_id: int, user_id: int, username: str, phone: str, text: str, post_type: str):
    """Сохраняем пост в БД"""
    try:
        supabase.table('published_posts').insert({
            'message_id': message_id,
            'chat_id': chat_id,
            'user_id': user_id,
            'username': username.lower() if username else '',
            'phone': phone,
            'post_text': text,
            'post_type': post_type
        }).execute()
        print(f" Сохранено в БД")
    except Exception as e:
        print(f"Ошибка сохранения в БД: {e}")


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Обработка сообщений из ГРУППЫ (чат)"""
    message = update.message
    if not message or not message.text:
        return
    
    # Только наш чат
    if message.chat_id != SOURCE_CHAT_ID:
        return
    
    # Фильтр служебных
    if await is_service_message(message):
        print("⏭️ Пропуск служебного сообщения из группы")
        return
    
    user_id = message.from_user.id if message.from_user else 0
    username = message.from_user.username if message.from_user else None
    text = message.text
    
    print(f"📨 Группа: @{username or user_id}: {text[:40]}...")
    
    # ИИ классификация
    classification = await classify_post(text)
    post_type = classification['type']
    print(f"🤖 ИИ: {post_type} - {classification['reason']}")
    
    # Запрещённый контент
    ok, reason = await check_banned(text)
    if not ok:
        print(f"❌ Запрещено: {reason}")
        return
    
    # Дубли
    phone = await extract_phone(text)
    ok, reason = await check_duplicate(user_id, username, phone, text)
    if not ok:
        print(f"❌ Дубликат: {reason}")
        return
    
    # Публикация в канал
    if post_type in ['SERVICE', 'SEARCH']:
        try:
            sent = await context.bot.send_message(
                chat_id=TARGET_CHANNEL_ID,
                text=f"{text}\n\n#шабашка_dnr"
            )
            
            await save_to_db(
                sent.message_id, message.chat_id, user_id, username, phone, text, post_type
            )
            
            print(f"✅ Опубликовано в канал!")
            await message.reply_text("✅ Ваш пост опубликован!\n\n📢 https://t.me/dnrsabbath")
            
        except Exception as e:
            print(f"❌ Ошибка публикации: {e}")
            await message.reply_text("❌ Ошибка при публикации.")


async def handle_channel_post(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Обработка СООБЩЕНИЙ КАНАЛУ (channel_post с forward_from)"""
    message = update.channel_post
    if not message or not message.text:
        return
    
    # Только наш канал
    if message.chat_id != TARGET_CHANNEL_ID:
        return
    
    # Проверяем, что это "сообщение каналу" (переслано от пользователя)
    forward_from = getattr(message, 'forward_from', None)
    if not forward_from:
        print("⏭️ Пропуск (не от пользователя)")
        return
    
    # Фильтр служебных
    if await is_service_message(message):
        print("⏭️ Пропуск служебного из канала")
        return
    
    user_id = forward_from.id
    username = forward_from.username
    text = message.text
    
    print(f"📨 Канал (предложено): @{username}: {text[:40]}...")
    
    # ИИ классификация
    classification = await classify_post(text)
    post_type = classification['type']
    print(f" ИИ: {post_type} - {classification['reason']}")
    
    # Запрещённый контент
    ok, reason = await check_banned(text)
    if not ok:
        print(f"❌ Запрещено: {reason}")
        # Можно удалить пост из канала
        try:
            await message.delete()
            print(f"🗑️ Удалён запрещённый пост")
        except:
            pass
        return
    
    # Дубли
    phone = await extract_phone(text)
    ok, reason = await check_duplicate(user_id, username, phone, text)
    if not ok:
        print(f"❌ Дубликат: {reason}")
        try:
            await message.delete()
            print(f"️ Удалён дубликат")
        except:
            pass
        return
    
    # Пост уже в канале, просто сохраняем в БД
    if post_type in ['SERVICE', 'SEARCH']:
        await save_to_db(
            message.message_id, message.chat_id, user_id, username, phone, text, post_type
        )
        print(f"✅ Сохранено в БД (уже в канале)")


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Команда /start"""
    await update.message.reply_text(
        " Бот-админ Шабашка DNR активен.\n\n"
        " Правила:\n"
        "✅ Услуги - 1 раз в день\n"
        "✅ Поиск мастеров - без ограничений\n"
        "❌ Без ссылок на каналы/сайты\n"
        "❌ Без дублей\n\n"
        "Команды:\n"
        "/stats - статистика\n"
        "/help - помощь"
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Команда /help"""
    await update.message.reply_text(
        "📋 Правила публикации:\n\n"
        "✅ УСЛУГИ - 1 раз в день\n"
        "✅ ПОИСК мастеров - без ограничений\n"
        "❌ Запрещены ссылки на каналы/сайты\n"
        "❌ Запрещены дубли\n"
        "❌ Запрещена коммерческая реклама\n\n"
        "Напишите пост в чат или предложите новость в канал - бот проверит и опубликует!"
    )


async def stats_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Команда /stats"""
    try:
        today = datetime.now().date()
        tomorrow = today + timedelta(days=1)
        
        total = supabase.table('published_posts').select('id', count='exact').execute()
        today_posts = supabase.table('published_posts').select('id', count='exact')\
            .gte('published_at', today.isoformat())\
            .lt('published_at', tomorrow.isoformat())\
            .execute()
        
        await update.message.reply_text(
            f"📊 Статистика:\n\n"
            f"Всего постов: {total.count}\n"
            f"Сегодня: {today_posts.count}"
        )
    except Exception as e:
        await update.message.reply_text(f"Ошибка: {e}")


def main():
    """Запуск бота"""
    app = Application.builder().token(BOT_TOKEN).build()
    
    # Команды
    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("stats", stats_command))
    
    # Сообщения из группы
    app.add_handler(MessageHandler(
        filters.TEXT & ~filters.COMMAND,
        handle_message
    ))
    
    # Сообщения каналу (channel_post)
    app.add_handler(MessageHandler(
        filters.TEXT & ~filters.COMMAND,
        handle_channel_post
    ))
    
    print("🤖 Бот запущен. Слушаю группу и канал...")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == '__main__':
    main()