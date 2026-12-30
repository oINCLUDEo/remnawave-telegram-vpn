"""/meshok, admins only: the state of the New Year bag, one bag to one person, and the mailing to everyone who pays.

Also ten days as a gift to those who paid once and left, and one reminder to those who have not thrown their bag:
the same panel.
"""

import html

from aiogram import Dispatcher, F, types
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database.crud.user import get_user_by_telegram_id, get_user_by_username
from app.database.models import User
from app.keyboards.icons import STYLE_DANGER, STYLE_PAY
from app.services import gift_bag_service
from app.utils.decorators import admin_required, error_handler
from app.utils.formatters import format_devices_count


_HELP = (
    'Один мешок одному человеку: <code>/meshok 123456789</code> или <code>/meshok @ник</code>.\n'
    'Себе: <code>/meshok я</code>.\n'
    'Подарок одному ушедшему: <code>/meshok подарок 123456789</code>.\n'
    'Посмотреть напоминание: <code>/meshok напоминание</code>.'
)


async def _panel(message: types.Message, db: AsyncSession) -> tuple[str, types.InlineKeyboardMarkup]:
    numbers = await gift_bag_service.stats(db)
    tariff = await gift_bag_service.get_bag_tariff(db)
    await gift_bag_service.load_photos(db)
    photos, emoji = gift_bag_service.has_photos(), gift_bag_service.has_emoji()
    inline_on = (await message.bot.get_me()).supports_inline_queries
    if tariff:
        traffic = f'{tariff.traffic_limit_gb} ГБ' if tariff.traffic_limit_gb else 'без лимита'
        gift = f'«{html.escape(tariff.name)}», {format_devices_count(tariff.device_limit, "ru")}, {traffic}'
    else:
        gift = 'тариф не найден, укажите GIFT_BAG_TARIFF_ID'
    lines = [
        '🎒 <b>Новогодний мешок</b>',
        '',
        f'Дни какого тарифа: {gift}',
        f'Картинки: {"загружены" if photos else "не загружены"}',
        f'Свои эмодзи: {"созданы" if emoji else "не созданы, в рассылке будут обычные"}',
        f'Карточки в чатах: {"включены" if inline_on else "выключены, нужен /setinline у @BotFather"}',
        '',
        f'Ждут сообщения: {numbers["to_send"]}',
        f'Получили мешок: {numbers["sent"]}',
        f'Кинули в чат: {numbers["thrown"]}, это те, у кого карточку хоть раз нажали',
        f'Вытащили дни: {numbers["pulled"]}, из них новых {numbers["pulled_new"]}',
        f'Подключились: {numbers["connected"]}',
        f'Не раздали за 5 дней: {numbers["full"]}, напомнили: {numbers["reminded"]}',
        '',
        '🎁 <b>10 дней тем, кто платил и ушёл</b>',
        f'Ждут подарка: {numbers["gone"]}',
        f'Получили сообщение: {numbers["gift_sent"]}, забрали: {numbers["gift_taken"]}',
        '',
        _HELP,
    ]
    rows = [[types.InlineKeyboardButton(text='Обновить', callback_data='gift_bag_admin:show')]]
    if not photos or not emoji:
        rows.insert(0, [types.InlineKeyboardButton(text='Загрузить картинки', callback_data='gift_bag_admin:photos')])
    if gift_bag_service.is_mailing():
        lines.insert(2, '<b>Рассылка идёт.</b>\n')
    elif gift_bag_service.is_over():
        lines.insert(2, '<b>Акция закончилась.</b>\n')
    else:
        if numbers['gone']:
            rows.insert(
                0,
                [
                    types.InlineKeyboardButton(
                        text=f'Подарить 10 дней ушедшим: {numbers["gone"]}', callback_data='gift_bag_admin:ask_gift'
                    )
                ],
            )
        if photos and inline_on and numbers['full']:
            rows.insert(
                0,
                [
                    types.InlineKeyboardButton(
                        text=f'Напомнить, кто не раздал: {numbers["full"]}', callback_data='gift_bag_admin:ask_remind'
                    )
                ],
            )
        if photos and tariff and inline_on and numbers['to_send']:
            rows.insert(
                0,
                [
                    types.InlineKeyboardButton(
                        text=f'Разослать всем, кто платит: {numbers["to_send"]}', callback_data='gift_bag_admin:ask'
                    )
                ],
            )
    return '\n'.join(lines), types.InlineKeyboardMarkup(inline_keyboard=rows)


@admin_required
@error_handler
async def gift_bag_command(message: types.Message, db_user: User, db: AsyncSession):
    parts = (message.text or '').split(maxsplit=1)
    whom = parts[1].strip() if len(parts) > 1 else ''
    if not whom:
        text, markup = await _panel(message, db)
        await message.answer(text, reply_markup=markup)
        return

    if whom.lower() == 'напоминание':  # the button appears on the fifth day, the words are wanted earlier
        await gift_bag_service.load_photos(db)
        await gift_bag_service.show_reminder(message.bot, message.chat.id)
        return
    gift = whom.lower().startswith('подарок ')
    if gift:
        whom = whom.split(maxsplit=1)[1]
    if whom.lower() in ('я', 'me'):
        user = db_user
    elif whom.lstrip('@').isdigit():
        user = await get_user_by_telegram_id(db, int(whom.lstrip('@')))
    else:
        user = await get_user_by_username(db, whom.lstrip('@'))
    if not user or not user.telegram_id:
        await message.answer('Такого человека в боте нет.')
        return
    if gift:
        if refusal := gift_bag_service.gift_refusal(user):
            await message.answer(f'❌ Не отправил: забрать не получится. Человек увидел бы «{refusal}».')
            return
        delivered = await gift_bag_service.send_gift(message.bot, user.id)
        await message.bot.send_message(
            message.chat.id, '✅ Подарок отправлен' if delivered else '❌ Не дошло, человек заблокировал бот'
        )
        return
    await gift_bag_service.load_photos(db)
    if not gift_bag_service.has_photos():
        await message.answer('Сначала загрузите картинки: /meshok')
        return
    delivered = await gift_bag_service.send_bag(message.bot, user.id)
    lines = []
    if not delivered:
        lines.append('❌ Не дошло, человек заблокировал бот')
    elif user.id != db_user.id:  # one's own bag is already on the screen
        lines.append('✅ Мешок отправлен')
    if not gift_bag_service.has_paid_subscription(user):
        lines.append('⚠️ Платной подписки нет, поэтому дни за друзей начислить будет некуда')
    if lines:
        await message.bot.send_message(message.chat.id, '\n'.join(lines))  # ``answer`` would add the menu banner


@admin_required
@error_handler
async def gift_bag_button(callback: types.CallbackQuery, db_user: User, db: AsyncSession):
    action = callback.data.split(':', 1)[1]
    if action == 'photos':
        await callback.answer('Загружаю…')
        await gift_bag_service.upload_photos(callback.bot, db, callback.message.chat.id, callback.from_user.id)
    elif action in ('ask', 'ask_gift', 'ask_remind'):  # the message itself first, as people will see it
        numbers = await gift_bag_service.stats(db)
        await gift_bag_service.load_photos(db)
        if action == 'ask_remind':
            await gift_bag_service.show_reminder(callback.bot, callback.message.chat.id)
            question = (
                f'Отправить это напоминание всем, кто за пять дней не раздал мешок? Людей: <b>{numbers["full"]}</b>.'
            )
        elif action == 'ask_gift':
            await gift_bag_service.show_gift(callback.bot, callback.message.chat.id)
            question = f'Отправить этот подарок всем, кто платил и ушёл? Людей: <b>{numbers["gone"]}</b>.'
        else:
            question = f'Отправить мешок всем, кто платит? Людей: <b>{numbers["to_send"]}</b>.'
        await callback.message.answer(
            f'{question}\nОтменить рассылку нельзя.',
            reply_markup=types.InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        types.InlineKeyboardButton(
                            text='Да, разослать',
                            callback_data=f'gift_bag_admin:{action.replace("ask", "send")}',
                            style=STYLE_DANGER,
                        ),
                        types.InlineKeyboardButton(text='Нет', callback_data='gift_bag_admin:no', style=STYLE_PAY),
                    ]
                ]
            ),
        )
        await callback.answer()
        return
    elif action in ('send', 'send_gift', 'send_remind', 'no'):
        kind = {'send': 'bag', 'send_gift': 'gift', 'send_remind': 'remind'}.get(action)
        started = bool(kind) and gift_bag_service.start_mailing(callback.bot, callback.from_user.id, kind)
        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except TelegramBadRequest:
            pass
        await callback.answer('Рассылка пошла, напишу, когда закончится' if started else 'Ничего не отправлено')
        return
    else:
        await callback.answer()

    text, markup = await _panel(callback.message, db)
    if action == 'show':
        try:
            await callback.message.edit_text(text, reply_markup=markup)
        except TelegramBadRequest as error:
            if 'not modified' not in str(error).lower():
                raise
    else:
        await callback.message.answer(text, reply_markup=markup)


@error_handler
async def take_gift_button(callback: types.CallbackQuery, db_user: User):
    """«Забрать 10 дней» under the gift. The only button here for people, not for admins."""
    if refusal := await gift_bag_service.take_gift(callback.bot, db_user.id):
        await callback.answer(refusal, show_alert=True)
        return
    await callback.answer()
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except TelegramBadRequest:
        pass


def register_handlers(dp: Dispatcher):
    dp.message.register(gift_bag_command, Command('meshok'))
    dp.callback_query.register(gift_bag_button, F.data.startswith('gift_bag_admin:'))
    dp.callback_query.register(take_gift_button, F.data == gift_bag_service.GIFT_CALLBACK)
