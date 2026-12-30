"""Every word of the New Year bag («Мешок»), in one place: the texts change more often than the code.

Russian only, like the campaign itself. Telegram HTML; a caption holds up to 1024 characters, a popup 200.
In a private chat the bot draws some emoji as its own line icons (app/keyboards/text_icons.py),
in other people's chats they stay as typed. «~» here is a non-breaking space.
"""

import html
import re

from app.utils.formatters import _slavic_plural, format_days_declension


def _t(text: str) -> str:
    return text.replace('~', '\u00a0')


def _days(days: int) -> str:
    return format_days_declension(days, 'ru').replace(' ', '\u00a0')


THROW_BUTTON = '🎅 Раздать мешок'
THROW_MORE_BUTTON = '💬 Позвать ещё друга'
PULL_BUTTON = '🫳 Вытащить дни'
TRIAL_BUTTON = '🎁 Попробовать бесплатно'
KEEP_BUTTON = '💳 Оставить VPN'
INLINE_TITLE = 'Мешок: 100 дней VPN на пятерых'
GIFT_BUTTON = '🎁 Забрать 10 дней'

# Popups over the card. After «Start» the same words come as a message.
ALREADY_HAS_ULYA = _t('Этот мешок для новеньких, а у вас Ulya уже есть~🎁')
ALREADY_HAS_ULYA_AND_BAG = _t('Этот мешок для новеньких, а ваш лежит в боте~🎁')
PAID_BEFORE = _t('Мешок только для новых, а продлить Ulya можно в боте~💜')
PULLED_ELSEWHERE = _t('Дни можно вытащить только один раз, а вы уже тянули~😄')
OWN_BAG = _t('Это ваш мешок, тянуть из него могут только друзья~🎁')
CLOSED = 'Праздники кончились, мешок закрыт'
BROKEN = 'Не получилось вытащить дни. Попробуйте ещё раз через минуту'
GIFT_TAKEN = _t('Вы уже забрали подарок~💜')
GIFT_HAS_ULYA = _t('У вас уже есть подписка, VPN работает~💜')
GIFT_NEVER_PAID = 'Подарок для тех, у кого раньше была платная подписка'
GIFT_SAMPLE = 'Это образец, по нему дни не выдаются. У людей кнопка включит VPN'
GIFT_OVER = 'Подарок можно было забрать до 10 января'


def owner_intro(bag: str, mandarin: str) -> str:
    """Under the banner that says «Деда Мороза заблокировали». The two emoji are the campaign's own."""
    return _t(
        f"""🎅 <b>Подмените Деда Мороза</b>
<blockquote>{bag} Друзьям: <b>100~дней VPN</b> на пятерых
{mandarin} Вам: <b>10~дней</b> за подключение друга
🎄 Раздать можно до <b>10~января</b></blockquote>

Нажмите кнопку, пересылка не сработает~👇"""
    )


def owner_reminder(bag: str, mandarin: str) -> str:
    """Once, to those whose bag nobody has touched. People advise a VPN to one friend rather than to a whole chat."""
    return _t(
        f"""🎅 <b>Ваш мешок ещё полный</b>

Отдать можно и~одному другу, не~обязательно в~чат.
<blockquote>{bag} Другу: <b>от~10 до~30~дней VPN</b>
{mandarin} Вам: <b>10~дней</b>, когда он подключится
🎄 Раздать можно до <b>10~января</b></blockquote>

Нажмите кнопку и~выберите, кому~👇"""
    )


# The card goes out from the owner's name, into a chat or to one friend: «у меня», and neither «ты» nor «вы».
_CARD_FULL = _t(
    """🎅 <b>Подменяю Деда Мороза</b>

В мешке бесплатный VPN~🎁
<blockquote>Кому-то 10~дней
А кому-то целый месяц~👑</blockquote>"""
)
_HURRY = _t('\n\nУспеть можно до 10~января.')  # only when it is near

_HOW_MANY = {3: 'Трое', 4: 'Четверо', 5: 'Пятеро'}
_LINK_RE = re.compile(r'@|https?:|www\.|t\.me|\w\.(?:ru|com|net|org|me|io|xyz|site|online|рф)\b', re.IGNORECASE)


def person(name: str | None) -> str:
    """A first name fit for someone else's chat: short, without the surname, and never a link or an advert."""
    name = ' '.join((name or '').split())
    if not name or _LINK_RE.search(name):
        return 'Друг'
    name = name.split()[0]
    return html.escape(name if len(name) <= 14 else name[:13] + '…')


def pulled_before(days: int) -> str:
    return _t(f'Вы уже вытащили {_days(days)}, оставьте и другим~😄')


def empty(trial_days: int | None) -> str:
    """*trial_days* only for someone who can still take the free trial."""
    text = 'Последние дни только что забрали'
    return f'{text}, но {_days(trial_days)} можно взять и без мешка' if trial_days else text


def _prizes(days: list[int]) -> str:
    """«целый месяц 👑, 25 и 10 дней»."""
    days = sorted(days, reverse=True)
    parts = ['целый месяц\u00a0👑' if one == 30 else str(one) for one in days]
    if days[-1] != 30:
        parts[-1] = _days(days[-1])
    return ' и '.join(filter(None, [', '.join(parts[:-1]), parts[-1]]))


def _list(taken: list[tuple[str | None, int]]) -> str:
    """Who pulled what. Without a name is someone who did not come by this card: the people here may not know them."""
    rows = [f'{name} – {_prizes([days])}' for name, days in taken if name]
    others = [days for name, days in taken if not name]
    if others:
        rows.append(f'{"Ещё" if rows else "Уже"} вытащили: {_prizes(others)}')
    return f'<blockquote>{chr(10).join(rows)}</blockquote>' if rows else ''


def card(taken: list[tuple[str | None, int]], left: list[int], *, hurry: bool = False) -> str:
    """The bag in a friend's chat while there is something in it. *taken* in the order of pulling."""
    end = _HURRY if hurry else ''
    if not taken:
        return _CARD_FULL + end
    if len(left) == 1:
        title = f'⏳ <b>В мешке последние {_free_days(left[0])} VPN</b>'
    else:
        title = f'⏳ <b>В мешке ещё {_free_days(sum(left))} VPN</b>'
    month = '\n\nЦелый месяц пока никому не выпал\u00a0👑' if 30 in left else ''
    return f'{title}{month}\n{_list(taken)}{end}'


def _free_days(days: int) -> str:
    return f'{days}\u00a0{_slavic_plural(days, "бесплатный день", "бесплатных дня", "бесплатных дней")}'


def _took(seconds: float) -> str:
    """« за 5 часов», or nothing when it took more than a day: that is not worth telling."""
    minutes = int(seconds // 60)
    if minutes < 2:
        return ' за минуту'
    if minutes < 60:
        return f' за {minutes} {_slavic_plural(minutes, "минуту", "минуты", "минут")}'
    hours = minutes // 60
    if hours >= 24:
        return ''
    return ' за час' if hours == 1 else f' за {hours} {_slavic_plural(hours, "час", "часа", "часов")}'


def _without_bag(trial_days: int | None) -> str:
    return f'\nVPN можно попробовать и без мешка, {_days(trial_days)} бесплатно.' if trial_days else ''


def card_empty(taken: list[tuple[str | None, int]], seconds: float, trial_days: int | None) -> str:
    results = _list(sorted(taken, key=lambda one: -one[1]))
    return f'🎉 <b>Мешок разобрали{_took(seconds)}</b>\n{results}{_without_bag(trial_days)}'


def card_closed(taken: list[tuple[str | None, int]], trial_days: int | None) -> str:
    results = _list(sorted(taken, key=lambda one: -one[1]))
    return f'🎄 <b>Праздники кончились, мешок закрыт</b>\n{results}{_without_bag(trial_days)}'


def friend_got(days: int, until: str, traffic_gb: int) -> str:
    # The gigabytes are named at once: when they run out, the VPN turns off completely.
    gigabytes = _t(f' Для мобильного интернета есть {traffic_gb}~ГБ.') if traffic_gb else ''
    if days == 30:
        return f'👑 <b>Вы вытащили целый месяц VPN</b>\n\nОн уже идёт и закончится {until}.{gigabytes}'
    return f'🎉 <b>Вы вытащили {_days(days)} VPN</b>\n\nОни уже идут и закончатся {until}.{gigabytes}'


def friend_ending(when: str, price: str | None) -> str:
    keep = f'Оставить его можно за {price}' if price else 'Его можно оставить'
    return f'🎒 <b>VPN из мешка закончится {when}</b>\n\n{keep}, заново настраивать ничего не придётся.'


def owner_connected(connected: int, is_empty: bool) -> str:
    title, goal = {
        1: ('Подключился первый друг, у вас +10~дней', 'Ещё двое, и наберётся бесплатный месяц.'),
        2: ('Подключились двое, у вас +20~дней', 'Ещё один друг, и наберётся бесплатный месяц.'),
        3: ('Подключились трое, месяц ваш', 'Если подключатся ещё двое, будет уже 50~дней.'),
        4: ('Подключились четверо, у вас +40~дней', 'Ещё один друг, и будет 50~дней.'),
        5: ('Подключились все, у вас +50~дней', 'Вы раздали весь мешок. С~наступающим~💜'),
    }[connected]
    if is_empty and connected < 5:
        goal = 'Мешок уже разобрали. Напомните остальным включить VPN, и дни придут за каждого.'
    return _t(f'🎉 <b>{title}</b>\n\n{goal}')


def owner_not_connected(names: list[str]) -> str:
    if len(names) == 1:
        return _t(f'🎒 <b>{names[0]} пока без~VPN</b>\n\nНапомните включить, и вам придёт 10~дней.')
    remind = 'Напомните им включить, и за каждого вам придёт 10~дней.'
    if len(names) == 2:
        return _t(f'🎒 <b>{" и ".join(names)} пока без~VPN</b>\n\n{remind}')
    return _t(f'🎒 <b>{_HOW_MANY[len(names)]} друзей пока без~VPN</b>\n\n{remind}\n\n{", ".join(names)}')


# ---------- ten days for those who paid once and left


def gift_intro(bag: str, mandarin: str) -> str:
    """Under the banner that says «10 дней VPN в подарок»."""
    return _t(
        f"""🎄 <b>Включим вам VPN на праздники</b>
<blockquote>{bag} Бесплатно, деньги не спишутся
{mandarin} Тариф и настройки прежние</blockquote>

Забрать можно до <b>10~января</b>~👇"""
    )


def gift_on(until: str, traffic_gb: int, same_link: bool) -> str:
    """*same_link*: the app set up before works again by itself."""
    gigabytes = f' Для мобильного интернета есть {traffic_gb}~ГБ.' if traffic_gb else ''
    how = (
        'Откройте приложение, настраивать заново не~нужно.\n\nНет приложения? Жмите сюда~👇'
        if same_link
        else 'Осталось подключить приложение~👇'
    )
    return _t(f'🎉 <b>VPN снова включён</b>\n\nРаботает до <b>{until}</b>, тариф прежний.{gigabytes}\n{how}')


# ---------- for the admins' chat


def admin_person(name: str | None, username: str | None, telegram_id: int | None) -> str:
    parts = [html.escape(name or 'Без имени')]
    if username:
        parts.append(f'@{html.escape(username)}')
    if telegram_id:
        parts.append(f'<code>{telegram_id}</code>')
    return ', '.join(parts)


def _admin_total(pulled: int, connected: int) -> str:
    return f'📊 <b>Всего по мешкам:</b> вытащили {pulled}, подключились {connected}'


def admin_pulled(
    *,
    friend: str,
    was_known: bool,
    days: int,
    until: str,
    tariff: str,
    owner: str,
    left: list[int],
    pulled: int,
    connected: int,
) -> str:
    in_bag = f'осталось {len(left)} из 5 ({_prizes(left)})' if left else 'пусто, разобрали всё'
    return f"""🎒 <b>ВЫТАЩИЛИ ДНИ ИЗ МЕШКА</b>

👤 <b>Друг:</b> {friend}
👥 <b>Статус:</b> {'🔄 Был в боте, но не платил' if was_known else '🆕 Новый'}
🎁 <b>Вытащил:</b> {_days(days)}, до {until}
📦 <b>Тариф:</b> {tariff}

🎅 <b>Чей мешок:</b> {owner}
🎒 <b>В мешке:</b> {in_bag}

{_admin_total(pulled, connected)}"""


def admin_gift(*, person: str, tariff: str, until: str, sent: int, taken: int) -> str:
    return f"""🎁 <b>УШЕДШИЙ ЗАБРАЛ 10 ДНЕЙ</b>

👤 <b>Кто:</b> {person}
📦 <b>Тариф:</b> {tariff}
📅 <b>Работает до:</b> {until}

📊 <b>Всего:</b> забрали {taken} из {sent}"""


def admin_connected(
    *,
    friend: str,
    days: int,
    taken_at: str,
    owner: str,
    owner_until: str | None,
    was_told: bool,
    from_bag: int,
    pulled: int,
    connected: int,
) -> str:
    reward = f'+10 дней, теперь до {owner_until}' if owner_until else '⚠️ дни не начислены, платной подписки нет'
    not_told = '' if was_told else '\n⚠️ Сообщение хозяину не дошло'
    return f"""✅ <b>ДРУГ ИЗ МЕШКА ПОДКЛЮЧИЛСЯ</b>

👤 <b>Друг:</b> {friend}
🎁 <b>Вытащил:</b> {_days(days)}, {taken_at}

🎅 <b>Хозяин мешка:</b> {owner}
➕ <b>Хозяину:</b> {reward}{not_told}
🤝 <b>Подключились из этого мешка:</b> {from_bag} из 5

{_admin_total(pulled, connected)}"""
