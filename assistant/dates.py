import re
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

MOSCOW = ZoneInfo('Europe/Moscow')


def moscow_today() -> date:
    return datetime.now(MOSCOW).date()


def relative_day(value: str, today: date) -> date | None:
    value = re.sub(r'^(?:до|к|в|на|не позднее)\s+', '', value.casefold().strip().rstrip('.!?'))
    days = {'вчера': -1, 'сегодня': 0, 'завтра': 1, 'послезавтра': 2}
    if value in days:
        return today + timedelta(days=days[value])
    weekdays = (('понедельник', 'понедельника'), ('вторник', 'вторника'), ('среда', 'среду', 'среды'),
                ('четверг', 'четверга'), ('пятница', 'пятницу', 'пятницы'),
                ('суббота', 'субботу', 'субботы'), ('воскресенье', 'воскресенья'))
    for weekday, names in enumerate(weekdays):
        if value in names:
            return today + timedelta(days=(weekday - today.weekday()) % 7)
    return None
