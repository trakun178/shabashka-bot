import os
import re
import json
from groq import Groq
from knowledge import get_channel_knowledge

groq_client = Groq(api_key=os.getenv("GROQ_API_KEY"))

# Регулярка для поиска ссылок
URL_PATTERN = re.compile(
    r'(https?://\S+|www\.\S+|t\.me/\S+|tg://\S+|@\w{4,}|[a-zA-Z0-9-]+\.[a-zA-Z]{2,}\S*)',
    re.IGNORECASE
)

# Ключевые слова коммерции
COMMERCIAL_KEYWORDS = ["продам", "куплю", "сдам", "сдаю", "аренда", "сниму", "продажа", "купить", "продать"]


async def classify_message(message_text: str, chat_id: int) -> dict:
    """
    Возвращает: {"category": "SERVICE|SEARCH|COMMERCIAL|OTHER", "reason": "..."}
    COMMERCIAL = любая реклама, ссылки, продам/куплю/сдам/аренда.
    """
    if not message_text:
        return {"category": "OTHER", "reason": "Пустое сообщение"}

    # Быстрая проверка: если есть ссылки — сразу COMMERCIAL (платная реклама)
    if URL_PATTERN.search(message_text):
        return {
            "category": "COMMERCIAL",
            "reason": f"Обнаружена ссылка: {URL_PATTERN.search(message_text).group(0)}"
        }

    # Быстрая проверка: коммерческие ключевые слова
    lower_text = message_text.lower()
    for word in COMMERCIAL_KEYWORDS:
        if word in lower_text.split():
            return {
                "category": "COMMERCIAL",
                "reason": f"Обнаружено коммерческое слово: {word}"
            }

    # Если быстрые проверки не сработали — подключаем ИИ
    knowledge = await get_channel_knowledge(chat_id)

    prompt = f"""
Ты — ИИ-модератор чата "Шабашка DNR" (Донецк, Макеевка). Классифицируй сообщение.

База знаний о канале (актуальная тематика и правила):
{knowledge}

КАТЕГОРИИ:
- SERVICE: человек предлагает свои услуги (мастер, ремонт, ногти, перевозки и т.д.).
- SEARCH: человек ищет мастера или работника.
- COMMERCIAL: реклама, ссылки на внешние ресурсы, слова "продам", "куплю", "сдам", "аренда", ссылки на другие каналы/сайты/паблики/группы. Это платные объявления, их нужно блокировать.
- OTHER: прочее (болтовня, вопросы, спам не по теме).

ВАЖНО:
- Любые ссылки (t.me, http, www, @username) = COMMERCIAL.
- Слова про продажу/покупку/аренду = COMMERCIAL (это не услуга, а торговля).
- Услуги мастеров = SERVICE.

Сообщение: "{message_text}"

Ответь СТРОГО в JSON-формате:
{{"category": "SERVICE|SEARCH|COMMERCIAL|OTHER", "reason": "краткое объяснение"}}
"""
    try:
        response = groq_client.chat.completions.create(
            model="llama-3.3-70b-versatile",
            messages=[
                {"role": "system", "content": "Ты — модератор. Отвечай только валидным JSON."},
                {"role": "user", "content": prompt}
            ],
            temperature=0.2,
            response_format={"type": "json_object"}
        )
        result = json.loads(response.choices[0].message.content)
        return {
            "category": result.get("category", "OTHER"),
            "reason": result.get("reason", "")
        }
    except Exception as e:
        print(f"Ошибка классификации: {e}")
        return {"category": "OTHER", "reason": f"Ошибка ИИ: {e}"}