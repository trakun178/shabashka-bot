import time as time_module
from datetime import datetime, timezone, timedelta
from pytz import timezone as pytz_timezone

MOSCOW_TZ = pytz_timezone("Europe/Moscow")

def is_working_hours() -> bool:
    """Проверяет, сейчас ли рабочее время бота (07:07 — 23:46 МСК)"""
    now = datetime.now(MOSCOW_TZ)
    current_time = now.hour * 60 + now.minute
    start_time = 7 * 60 + 7    # 07:07
    end_time = 23 * 60 + 46    # 23:46
    return start_time <= current_time <= end_time


async def notify_schedule_change(bot, admin_chat_id: int, is_starting: bool):
    """Уведомляет админа о начале/окончании рабочего дня"""
    if is_starting:
        await bot.send_message(admin_chat_id, "🟢 <b>07:07 МСК</b> — Бот начал работу!", parse_mode="HTML")
    else:
        await bot.send_message(admin_chat_id, "🔴 <b>23:46 МСК</b> — Бот ушёл отдыхать.", parse_mode="HTML")