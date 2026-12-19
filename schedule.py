import time as time_module
from datetime import datetime
from pytz import timezone as pytz_timezone

MOSCOW_TZ = pytz_timezone('Europe/Moscow')


def is_working_hours() -> bool:
    """✅ Бот работает КРУГЛОСУТОЧНО — сон отключён."""
    return True


async def notify_schedule_change(bot, admin_id: int, is_wake_up: bool):
    """Уведомления о пробуждении/отбое отключены (бот не спит)."""
    return