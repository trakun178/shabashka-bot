import os
import asyncio
from datetime import datetime, timedelta
from supabase import create_client
from groq import Groq

supabase = create_client(os.getenv("SUPABASE_URL"), os.getenv("SUPABASE_KEY"))
groq_client = Groq(api_key=os.getenv("GROQ_API_KEY"))

async def learn_channel_knowledge(bot, chat_id: int) -> str:
    """
    ИИ самостоятельно изучает тематику канала:
    1. Читает описание чата и закреплённые сообщения (правила).
    2. Анализирует историю сообщений за последние 3 дня.
    3. Формирует сводное "знание" о тематике и сохраняет в БД.
    """
    raw_info = ""

    # 1. Читаем описание чата
    try:
        chat = await bot.get_chat(chat_id)
        if chat.description:
            raw_info += f"Описание чата:\n{chat.description}\n\n"
    except Exception as e:
        print(f"Не удалось получить описание: {e}")

    # 2. Читаем закреплённое сообщение (правила канала)
    try:
        chat = await bot.get_chat(chat_id)
        if chat.pinned_message and chat.pinned_message.text:
            raw_info += f"Закреплённые правила:\n{chat.pinned_message.text}\n\n"
    except Exception as e:
        print(f"Не удалось получить закреп: {e}")

    # 3. Берём историю сообщений за последние 3 дня из нашей БД
    # ИСПРАВЛЕНИЕ: используем правильный формат даты для Supabase (UTC)
    three_days_ago = (datetime.utcnow() - timedelta(days=3)).isoformat() + "Z"
    
    history = supabase.table("message_history") \
        .select("text") \
        .eq("chat_id", chat_id) \
        .gte("created_at", three_days_ago) \
        .order("created_at", desc=True) \
        .limit(100) \
        .execute()

    if history.data:
        texts = "\n".join([h["text"] for h in history.data if h.get("text")])
        raw_info += f"Примеры недавних сообщений:\n{texts}\n"

    if not raw_info.strip():
        return "Информация о канале пока не собрана."

    # 4. ИИ (Groq) формирует сжатое "знание"
    summary_prompt = f"""
Ты — аналитик. Проанализируй информацию о локальном чате "Шабашка DNR" (Донецк, Макеевка) и сформируй краткую сводку (до 500 слов) о:
- Тематике чата (какие услуги чаще всего обсуждаются)
- Правилах, если они указаны
- Типичных запросах пользователей

Информация:
{raw_info}

Ответь только сжатой сводкой, без лишних слов.
"""
    try:
        response = groq_client.chat.completions.create(
            model="llama-3.3-70b-versatile",
            messages=[{"role": "user", "content": summary_prompt}],
            temperature=0.3,
        )
        summary = response.choices[0].message.content.strip()

        # Сохраняем в БД
        supabase.table("channel_knowledge").insert({
            "chat_id": chat_id,
            "content": summary
        }).execute()

        return summary
    except Exception as e:
        print(f"Ошибка при генерации знания: {e}")
        return raw_info[:1000]  # fallback


async def get_channel_knowledge(chat_id: int) -> str:
    """Получает последнюю сохранённую базу знаний"""
    result = supabase.table("channel_knowledge") \
        .select("content") \
        .eq("chat_id", chat_id) \
        .order("created_at", desc=True) \
        .limit(1) \
        .execute()
    if result.data:
        return result.data[0]["content"]
    return "База знаний ещё не сформирована. Используйте /learn."