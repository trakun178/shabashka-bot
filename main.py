import os
import re
from datetime import datetime, timedelta
from dotenv import load_dotenv
from telegram import Update
from telegram.ext import Application, CommandHandler, MessageHandler, filters, ContextTypes
from supabase import create_client, Client
from groq import Groq
import asyncio

# Загружаем переменные окружения
load_dotenv()

# Инициализация
BOT_TOKEN = os.getenv('BOT_TOKEN')
SUPABASE_URL = os.getenv('SUPABASE_URL')
SUPABASE_KEY = os.getenv('SUPABASE_KEY')
GROQ_API_KEY = os.getenv('GROQ_API_KEY')
SOURCE_CHAT_ID = int(os.getenv('SOURCE_CHAT_ID'))
TARGET_CHANNEL_ID = int(os.getenv('TARGET_CHANNEL_ID'))

# Клиенты
supabase: Client = create_client(SUPABASE_URL, SUPABASE_KEY)
groq_client = Groq(api_key=GROQ_API_KEY)

# Паттерны для поиска телефонов
PHONE_PATTERN = re.compile(r'(\+?3?8?\s?[\(]?\d{3}[\)]?\s?\d{3}[\s\-]?\d{2}[\s\-]?\d{2})')

async def classify_post(text: str) -> dict:
    """Классифицируем пост с помощью ИИ (Groq)"""
    
    prompt = f"""
Ты модератор Telegram-канала "Шабашка DNR" (Донецк, Макеевка).
Канал о работе, услугах, поиске мастеров.

Классифицируй пост на ОДНУ из категорий:

1. **SERVICE** - Мастер/специалист предлагает свои услуги
   Примеры: "Ремонт квартир", "Маникюр на дому", "Грузоперевозки"

2. **SEARCH** - Кто-то ищет мастера/работника/услугу
   Примеры: "Ищу сантехника", "Нужен электрик", "Требуется уборщица"

3. **COMMERCIAL** - Коммерческая реклама, продажа товаров, ссылки на каналы/сайты
   Примеры: "Купите наш товар", "Подпишись на канал", "https://..."

4. **OTHER** - Не относится к работе/услугам

Правила:
- Если есть ссылки (t.me, http, https) → COMMERCIAL
- Если продают товары → COMMERCIAL
- Если предлагают услуги → SERVICE
- Если ищут работников → SEARCH

Текст поста:
{text}

Ответь ТОЛЬКО в формате JSON:
{{
    "type": "SERVICE|SEARCH|COMMERCIAL|OTHER",
    "reason": "краткое объяснение",
    "has_phone": true/false,
    "has_links": true/false
}}
"""

    try:
        response = groq_client.chat.completions.create(
            model="llama-3.3-70b-versatile",
            messages=[{"role": "user", "content": prompt}],
            temperature=0.1,
            max_tokens=200
        )
        
        result = response.choices[0].message.content.strip()
        # Извлекаем JSON из ответа
        if "```json" in result:
            result = result.split("```json")[1].split("```")[0].strip()
        elif "```" in result:
            result = result.split("```")[1].split("```")[0].strip()
        
        import json
        return json.loads(result)
    
    except Exception as e:
        print(f"Ошибка классификации: {e}")
        return {"type": "OTHER", "reason": "Ошибка ИИ", "has_phone": False, "has_links": False}

async def extract_phone(text: str) -> str:
    """Извлекаем телефон из текста"""
    match = PHONE_PATTERN.search(text)
    return match.group(1) if match else ""

async def check_duplicate(user_id: int, username: str, phone: str, post_type: str) -> tuple:
    """Проверяем дубли и лимиты"""
    
    today = datetime.now().date()
    
    # Проверяем дубли по телефону за сегодня
    if phone:
        duplicate = supabase.table('published_posts')\
            .select('*')\
            .eq('phone', phone)\
            .eq('post_date', today)\
            .execute()
        
        if duplicate.data:
            return (False, "Дубликат по номеру телефона (уже было сегодня)")
    
    # Проверяем дубли по username за сегодня
    if username:
        duplicate = supabase.table('published_posts')\
            .select('*')\
            .eq('username', username.lower())\
            .eq('post_date', today)\
            .execute()
        
        if duplicate.data:
            return (False, "Дубликат по имени пользователя")
    
    # Проверяем лимит "1 услуга в день"
    if post_type == 'SERVICE':
        user_posts = supabase.table('user_daily_posts')\
            .select('post_count')\
            .eq('user_id', user_id)\
            .eq('phone', phone)\
            .eq('post_date', today)\
            .execute()
        
        if user_posts.data and user_posts.data[0]['post_count'] >= 1:
            return (False, "Превышен лимит: 1 услуга в день")
    
    return (True, "OK")

async def check_banned_content(text: str) -> tuple:
    """Проверяем на запрещённый контент"""
    
    banned = supabase.table('banned_content').select('*').execute()
    
    for item in banned.data:
        if item['keyword'].lower() in text.lower():
            return (False, f"Запрещено: {item['content_type']} - {item['keyword']}")
    
    return (True, "OK")

async def process_post(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Обрабатываем новый пост из чата"""
    
    message = update.message
    if not message or not message.text:
        return
    
    # Извлекаем данные
    user_id = message.from_user.id
    username = message.from_user.username
    text = message.text
    
    print(f"📨 Новый пост от @{username or user_id}")
    
    # 1. Классифицируем пост с помощью ИИ
    classification = await classify_post(text)
    post_type = classification['type']
    
    print(f"🤖 ИИ определил: {post_type} - {classification['reason']}")
    
    # 2. Проверяем на запрещённый контент
    is_allowed, reason = await check_banned_content(text)
    if not is_allowed:
        print(f"❌ Запрещено: {reason}")
        await message.reply_text(f"❌ Пост не опубликован.\n\nПричина: {reason}")
        return
    
    # 3. Извлекаем телефон
    phone = await extract_phone(text)
    
    # 4. Проверяем дубли и лимиты
    is_allowed, reason = await check_duplicate(user_id, username, phone, post_type)
    if not is_allowed:
        print(f"❌ Дубликат: {reason}")
        await message.reply_text(f"❌ Пост не опубликован.\n\nПричина: {reason}")
        return
    
    # 5. Форматируем пост для публикации
    formatted_text = f"{text}\n\n#шабашка_dnr"
    
    # 6. Публикуем в канал
    try:
        sent_message = await context.bot.send_message(
            chat_id=TARGET_CHANNEL_ID,
            text=formatted_text,
            parse_mode='HTML'
        )
        
        # 7. Сохраняем в базу
        supabase.table('published_posts').insert({
            'message_id': sent_message.message_id,
            'chat_id': message.chat_id,
            'user_id': user_id,
            'username': username,
            'phone': phone,
            'post_text': text,
            'post_type': post_type
        }).execute()
        
        # Обновляем счётчик
        if post_type == 'SERVICE':
            supabase.table('user_daily_posts').upsert({
                'user_id': user_id,
                'username': username,
                'phone': phone,
                'post_date': datetime.now().date(),
                'post_count': 1
            }, on_conflict='user_id,phone,post_date').execute()
        
        print(f"✅ Опубликовано в канал!")
        await message.reply_text("✅ Ваш пост опубликован в канале!\n\n📢 https://t.me/dnrsabbath")
        
    except Exception as e:
        print(f"❌ Ошибка публикации: {e}")
        await message.reply_text("❌ Ошибка при публикации. Попробуйте позже.")

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Команда /start"""
    await update.message.reply_text(
        " Привет! Я бот-админ канала Шабашка DNR.\n\n"
        "📋 Правила:\n"
        "✅ Услуги - 1 раз в день\n"
        "✅ Поиск мастеров - без ограничений\n"
        "❌ Без ссылок на каналы/сайты\n\n"
        "Просто напишите пост в чат, и я его проверю и опубликую!"
    )

async def stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Команда /stats - статистика"""
    today = datetime.now().date()
    
    total = supabase.table('published_posts').select('*', count='exact').execute()
    today_posts = supabase.table('published_posts')\
        .select('*', count='exact')\
        .gte('published_at', today.isoformat())\
        .execute()
    
    await update.message.reply_text(
        f" Статистика:\n\n"
        f"Всего постов: {total.count}\n"
        f"Сегодня: {today_posts.count}"
    )

def main():
    """Запуск бота"""
    app = Application.builder().token(BOT_TOKEN).build()
    
    # Команды
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("stats", stats))
    
    # Обработка сообщений из чата
    app.add_handler(MessageHandler(
        filters.TEXT & ~filters.COMMAND,
        process_post
    ))
    
    print(" Бот запущен...")
    app.run_polling(allowed_updates=Update.ALL_TYPES)

if __name__ == '__main__':
    main()