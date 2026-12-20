import os
import time
import asyncio
from datetime import datetime, timedelta, timezone
from supabase import create_client  # type: ignore
from groq import Groq

# ✅ or "" убирает предупреждение "str | None нельзя присвоить str"
supabase = create_client(
    os.getenv("SUPABASE_URL") or "",
    os.getenv("SUPABASE_KEY") or ""
)
groq_client = Groq(api_key=os.getenv("GROQ_API_KEY"))

# ============================================================
# ✅ МОДЕЛИ GROQ: пробуем по очереди, если модель отключена (404)
# (тот же список, что и в classifier.py)
# ============================================================
GROQ_MODELS = [
    "meta-llama/llama-4-scout-17b-16e-instruct",
    "openai/gpt-oss-120b",
    "qwen/qwen3-32b",
    "llama-3.1-8b-instant",
    "llama-3.3-70b-versatile",
]

# Кэш базы знаний в памяти (10 минут), чтобы не дёргать БД на каждую классификацию
_knowledge_cache = {}
KNOWLEDGE_TTL = 600


# ============================================================
# 🔌 СИНХРОННЫЕ ОБЁРТКИ ДЛЯ SUPABASE (вызываются через asyncio.to_thread,
# чтобы не блокировать event loop бота)
# ============================================================

def _db_fetch_history(chat_id: int, since_iso: str) -> list:
    result = supabase.table("message_history") \
        .select("text") \
        .eq("chat_id", chat_id) \
        .gte("created_at", since_iso) \
        .order("created_at", desc=True) \
        .limit(100) \
        .execute()
    return result.data or []


def _db_save_knowledge(chat_id: int, content: str) -> None:
    supabase.table("channel_knowledge").insert({
        "chat_id": chat_id,
        "content": content
    }).execute()


def _db_load_knowledge(chat_id: int) -> str | None:
    result = supabase.table("channel_knowledge") \
        .select("content") \
        .eq("chat_id", chat_id) \
        .order("created_at", desc=True) \
        .limit(1) \
        .execute()
    if result.data:
        return result.data[0]["content"]
    return None


def _groq_summary(prompt: str) -> str | None:
    """Вызов Groq с автоперебором моделей при 404/недоступности."""
    for model in GROQ_MODELS:
        try:
            print(f"🔍 Groq (knowledge) попытка (модель: {model})...")
            response = groq_client.chat.completions.create(
                model=model,
                messages=[{"role": "user", "content": prompt}],
                temperature=0.3,
            )
            print(f"✅ Сводка собрана моделью {model}")
            return response.choices[0].message.content.strip()
        except Exception as e:
            err = str(e).lower()
            if any(k in err for k in ["model_not_found", "does not exist", "404", "decommissioned", "not found"]):
                print(f"⚠️ Модель {model} недоступна — пробую следующую...")
                continue
            print(f"❌ Groq ({model}) ошибка: {e}")
            continue
    print("❌ Все модели Groq недоступны!")
    return None


async def learn_channel_knowledge(bot, chat_id: int) -> str:
    """
    ИИ самостоятельно изучает тематику канала:
    1. Читает описание чата и закреплённые сообщения (правила).
    2. Анализирует историю сообщений за последние 3 дня.
    3. Формирует сводное "знание" о тематике и сохраняет в БД.
    """
    raw_info = ""

    # 1+2. ✅ Описание и закреп — ОДНИМ вызовом get_chat
    try:
        chat = await bot.get_chat(chat_id)
        if chat.description:
            raw_info += f"Описание чата:\n{chat.description}\n\n"
        if chat.pinned_message and chat.pinned_message.text:
            raw_info += f"Закреплённые правила:\n{chat.pinned_message.text}\n\n"
    except Exception as e:
        print(f"Не удалось получить информацию о чате: {e}")

    # 3. История сообщений за последние 3 дня из нашей БД (UTC)
    three_days_ago = (datetime.now(timezone.utc) - timedelta(days=3)).isoformat()
    try:
        history = await asyncio.to_thread(_db_fetch_history, chat_id, three_days_ago)
        if history:
            texts = "\n".join([h["text"] for h in history if h.get("text")])
            if texts:
                raw_info += f"Примеры недавних сообщений:\n{texts}\n"
    except Exception as e:
        print(f"Не удалось получить историю сообщений: {e}")

    if not raw_info.strip():
        return "Информация о канале пока не собрана."

    # 4. ИИ (Groq с фолбэком моделей) формирует сжатое "знание"
    summary_prompt = f"""
Ты — аналитик. Проанализируй информацию о локальном чате "Шабашка DNR" (Донецк, Макеевка) и сформируй краткую сводку (до 500 слов) о:
- Тематике чата (какие услуги чаще всего обсуждаются)
- Правилах, если они указаны
- Типичных запросах пользователей

Информация:
{raw_info}

Ответь только сжатой сводкой, без лишних слов.
"""

    summary = await asyncio.to_thread(_groq_summary, summary_prompt)
    if not summary:
        print("⚠️ ИИ недоступен — сохраняю сырую информацию (fallback)")
        summary = raw_info[:1000]

    # Сохраняем в БД и обновляем кэш
    try:
        await asyncio.to_thread(_db_save_knowledge, chat_id, summary)
        _knowledge_cache[chat_id] = (time.time(), summary)
        print("✅ База знаний сохранена в БД")
    except Exception as e:
        print(f"Ошибка при сохранении знания: {e}")

    return summary


async def get_channel_knowledge(chat_id: int) -> str:
    """Получает последнюю сохранённую базу знаний (с кэшем 10 минут)."""
    # Сначала смотрим в памяти
    cached = _knowledge_cache.get(chat_id)
    if cached and (time.time() - cached[0]) < KNOWLEDGE_TTL:
        return cached[1]

    # Потом в БД (в отдельном потоке, чтобы не блокировать бота)
    try:
        content = await asyncio.to_thread(_db_load_knowledge, chat_id)
        if content:
            _knowledge_cache[chat_id] = (time.time(), content)
            return content
    except Exception as e:
        print(f"Ошибка загрузки базы знаний: {e}")

    return "База знаний ещё не сформирована. Используйте /learn."