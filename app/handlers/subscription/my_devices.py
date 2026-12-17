"""The «Устройства» screen: the list, one device with its name, and a new subscription link."""

import html
from datetime import datetime
from typing import Any

import structlog
from aiogram import Dispatcher, F, types
from aiogram.fsm.context import FSMContext
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database.crud.device_name import (
    DEVICE_NAME_MAX,
    device_key,
    device_title,
    get_device_names,
    set_device_name,
)
from app.database.models import User
from app.keyboards.icons import icon_button, screen_title, tg_emoji
from app.keyboards.inline import get_back_keyboard
from app.localization.texts import get_texts
from app.services.remnawave_service import RemnaWaveService
from app.services.subscription_service import SubscriptionService
from app.states import SubscriptionStates
from app.utils.cache import RateLimitCache
from app.utils.formatters import format_human_date
from app.utils.pagination import paginate_list

from .devices import _get_remnawave_uuid, _resolve_subscription


logger = structlog.get_logger(__name__)

DEVICES_PER_PAGE = 5
CHANGE_LINK_PAUSE = 900  # seconds between two changes of the link


async def _panel_devices(panel_uuid: str) -> list[dict[str, Any]]:
    async with RemnaWaveService().get_api_client() as api:
        devices = (await api.get_user_devices_all(panel_uuid)).get('devices', [])
    devices = [d for d in devices if d.get('hwid')]
    return sorted(devices, key=lambda d: d.get('updatedAt') or d.get('createdAt') or '', reverse=True)


async def _find_device(panel_uuid: str | None, key: str | None) -> dict[str, Any] | None:
    if not panel_uuid or not key:
        return None
    return next((d for d in await _panel_devices(panel_uuid) if device_key(d['hwid']) == key), None)


def _icon(device: dict[str, Any]) -> str:
    platform = (device.get('platform') or '').lower()
    return {'windows': 'windows', 'ios': 'apple', 'macos': 'apple', 'android': 'android'}.get(platform, 'devices')


async def _context(callback: types.CallbackQuery, db_user: User, db: AsyncSession, state: FSMContext | None):
    """(subscription, its id, the panel uuid), or None when the person was already told why not."""
    texts = get_texts(db_user.language)
    subscription, sub_id = await _resolve_subscription(callback, db_user, db, state)
    if subscription is None:
        return None
    if subscription.is_trial:
        await callback.answer(
            texts.t('PAID_FEATURE_ONLY', '⚠️ Эта функция доступна только для платных подписок'), show_alert=True
        )
        return None
    panel_uuid = _get_remnawave_uuid(subscription, db_user)
    if not panel_uuid:
        await callback.answer(texts.t('DEVICE_UUID_NOT_FOUND', '❌ UUID пользователя не найден'), show_alert=True)
        return None
    if state:
        await state.set_state(None)  # left the naming screen by any button
    return subscription, sub_id, panel_uuid


async def _tell_no_list(callback: types.CallbackQuery, db_user: User, error: Exception) -> None:
    logger.error('Ошибка получения списка устройств', error=error)
    texts = get_texts(db_user.language)
    await callback.answer(
        texts.t('DEVICE_FETCH_INFO_ERROR', '❌ Ошибка получения информации об устройствах'), show_alert=True
    )


# ---------- the list


async def handle_device_management(
    callback: types.CallbackQuery, db_user: User, db: AsyncSession, state: FSMContext = None
):
    context = await _context(callback, db_user, db, state)
    if not context:
        return
    subscription, sub_id, panel_uuid = context
    texts = get_texts(db_user.language)
    try:
        devices = await _panel_devices(panel_uuid)
    except Exception as error:
        await _tell_no_list(callback, db_user, error)
        return

    if not devices:
        await callback.message.edit_text(
            texts.t('DEVICE_NONE_CONNECTED', 'ℹ️ У вас нет подключенных устройств'),
            reply_markup=get_back_keyboard(db_user.language),
        )
        await callback.answer()
        return

    page = int(callback.data.rsplit('_', 1)[1]) if callback.data.startswith('devices_page_') else 1
    pagination = paginate_list(devices, page=page, per_page=DEVICES_PER_PAGE)
    names = await get_device_names(db, db_user.id)

    if subscription.device_limit:
        count = texts.t('DEVICES_COUNT', 'Подключено: <b>{count} из {limit}</b>')
    else:
        count = texts.t('DEVICES_COUNT_UNLIMITED', 'Подключено: <b>{count}</b>')
    text = '\n\n'.join(
        [
            screen_title('devices', texts.t('SUBSCRIPTION_BTN_DEVICES', 'Устройства')),
            count.format(count=len(devices), limit=subscription.device_limit),
            texts.t(
                'DEVICES_HINT',
                'Нажмите на устройство, чтобы дать ему имя или отключить.\n\n'
                'Видите чужое? Отключите его и смените ссылку: по старой оно подключится снова.',
            ),
        ]
    )

    rows = [
        [icon_button(_icon(d), device_title(d, names)[:40], callback_data=f'device:{device_key(d["hwid"])}')]
        for d in pagination.items
    ]
    if pagination.total_pages > 1:
        nav = []
        if pagination.has_prev:
            nav.append(
                types.InlineKeyboardButton(
                    text=texts.t('PAGINATION_PREV', '⬅️'), callback_data=f'devices_page_{pagination.prev_page}'
                )
            )
        nav.append(
            types.InlineKeyboardButton(
                text=f'{pagination.page}/{pagination.total_pages}', callback_data='current_page'
            )
        )
        if pagination.has_next:
            nav.append(
                types.InlineKeyboardButton(
                    text=texts.t('PAGINATION_NEXT', '➡️'), callback_data=f'devices_page_{pagination.next_page}'
                )
            )
        rows.append(nav)
    rows.append([icon_button('link', texts.t('CHANGE_LINK_BTN', 'Сменить ссылку'), callback_data='change_link')])
    rows.append(
        [
            types.InlineKeyboardButton(
                text=texts.t('RESET_ALL_DEVICES_BUTTON', '🔄 Сбросить все устройства'),
                callback_data='reset_all_devices',
            )
        ]
    )
    back = f'sm:{sub_id}' if settings.is_multi_tariff_enabled() and sub_id else 'menu_subscription'
    rows.append([types.InlineKeyboardButton(text=texts.BACK, callback_data=back)])

    await callback.message.edit_text(
        text, reply_markup=types.InlineKeyboardMarkup(inline_keyboard=rows), parse_mode='HTML'
    )
    await callback.answer()


# ---------- one device


def _card(db_user: User, device: dict[str, Any], names: dict[str, str]) -> tuple[str, types.InlineKeyboardMarkup]:
    texts = get_texts(db_user.language)
    title, key = device_title(device, names), device_key(device['hwid'])
    program = (device.get('userAgent') or '').split('/')[0].strip()
    facts = [x for x in (device.get('deviceModel') if device['hwid'] in names else '', program) if x]
    lines = [f'{tg_emoji(_icon(device))} <b>{html.escape(title)}</b>']
    if facts:
        lines.append(html.escape(', '.join(facts)))
    seen = device.get('updatedAt')
    if seen:
        date = format_human_date(datetime.fromisoformat(seen.replace('Z', '+00:00')), db_user.language)
        lines.append(texts.t('DEVICE_LAST_SEEN', 'Было в сети {date}').format(date=date))
    return '\n'.join(lines), types.InlineKeyboardMarkup(
        inline_keyboard=[
            [icon_button('edit', texts.t('DEVICE_BTN_RENAME', 'Переименовать'), callback_data=f'device_name:{key}')],
            [icon_button('delete', texts.t('DEVICE_BTN_OFF', 'Отключить'), callback_data=f'device_off:{key}')],
            [types.InlineKeyboardButton(text=texts.BACK, callback_data='subscription_manage_devices')],
        ]
    )


async def _device_from_button(callback, db_user, db, state) -> tuple[str, dict[str, Any]] | None:
    """(the panel uuid, the device the button is about), or None when the person was already told why not."""
    context = await _context(callback, db_user, db, state)
    if not context:
        return None
    try:
        device = await _find_device(context[2], callback.data.split(':')[1])
    except Exception as error:
        await _tell_no_list(callback, db_user, error)
        return None
    if not device:
        texts = get_texts(db_user.language)
        await callback.answer(texts.t('DEVICE_RESET_NOT_FOUND', '❌ Устройство не найдено'), show_alert=True)
        return None
    return context[2], device


async def show_device(callback: types.CallbackQuery, db_user: User, db: AsyncSession, state: FSMContext):
    found = await _device_from_button(callback, db_user, db, state)
    if not found:
        return
    text, keyboard = _card(db_user, found[1], await get_device_names(db, db_user.id))
    await callback.message.edit_text(text, reply_markup=keyboard, parse_mode='HTML')
    await callback.answer()


async def ask_device_name(callback: types.CallbackQuery, db_user: User, db: AsyncSession, state: FSMContext):
    found = await _device_from_button(callback, db_user, db, state)
    if not found:
        return
    panel_uuid, device = found
    texts, key = get_texts(db_user.language), device_key(device['hwid'])
    names = await get_device_names(db, db_user.id)
    await state.update_data(device_panel_uuid=panel_uuid, device_key=key)
    await state.set_state(SubscriptionStates.naming_device)

    rows = [[types.InlineKeyboardButton(text=texts.BACK, callback_data=f'device:{key}')]]
    if device['hwid'] in names:
        reset = texts.t('DEVICE_RENAME_RESET', 'Вернуть прежнее имя')
        rows.insert(0, [types.InlineKeyboardButton(text=reset, callback_data=f'device_name_reset:{key}')])
    await callback.message.edit_text(
        texts.t(
            'DEVICE_RENAME_ASK',
            '✏️ <b>Как назвать «{device}»?</b>\n\nНапишите имя сообщением, до {limit} знаков. Например: Мамин телефон.',
        ).format(device=html.escape(device_title(device, names)), limit=DEVICE_NAME_MAX),
        reply_markup=types.InlineKeyboardMarkup(inline_keyboard=rows),
        parse_mode='HTML',
    )
    await callback.answer()


async def save_device_name(message: types.Message, db_user: User, db: AsyncSession, state: FSMContext):
    texts = get_texts(db_user.language)
    name = ' '.join(message.text.split())
    if len(name) > DEVICE_NAME_MAX:
        await message.answer(
            texts.t('DEVICE_RENAME_TOO_LONG', 'Слишком длинно. Напишите покороче, до {limit} знаков.').format(
                limit=DEVICE_NAME_MAX
            )
        )
        return
    data = await state.get_data()
    await state.set_state(None)
    try:
        device = await _find_device(data.get('device_panel_uuid'), data.get('device_key'))
    except Exception as error:
        logger.error('Ошибка получения списка устройств', error=error)
        device = None
    if not device:
        await message.answer(texts.t('DEVICE_RESET_NOT_FOUND', '❌ Устройство не найдено'))
        return
    await set_device_name(db, db_user.id, device['hwid'], name)
    text, keyboard = _card(db_user, device, {device['hwid']: name})
    await message.answer(text, reply_markup=keyboard, parse_mode='HTML')


async def reset_device_name(callback: types.CallbackQuery, db_user: User, db: AsyncSession, state: FSMContext):
    found = await _device_from_button(callback, db_user, db, state)
    if not found:
        return
    await set_device_name(db, db_user.id, found[1]['hwid'], None)
    text, keyboard = _card(db_user, found[1], {})
    await callback.message.edit_text(text, reply_markup=keyboard, parse_mode='HTML')
    await callback.answer()


async def disconnect_device(callback: types.CallbackQuery, db_user: User, db: AsyncSession, state: FSMContext):
    found = await _device_from_button(callback, db_user, db, state)
    if not found:
        return
    panel_uuid, device = found
    texts = get_texts(db_user.language)
    async with RemnaWaveService().get_api_client() as api:
        removed = await api.remove_device(panel_uuid, device['hwid'])
    if not removed:
        await callback.answer(texts.t('DEVICE_RESET_ERROR', '❌ Ошибка сброса устройства'), show_alert=True)
        return
    logger.info('Пользователь отключил устройство', telegram_id=db_user.telegram_id)
    await handle_device_management(callback, db_user, db, state)


# ---------- a new link


async def ask_change_link(callback: types.CallbackQuery, db_user: User, db: AsyncSession, state: FSMContext):
    if not await _context(callback, db_user, db, state):
        return
    texts = get_texts(db_user.language)
    await callback.message.edit_text(
        texts.t(
            'CHANGE_LINK_ASK',
            '🔗 <b>Сменить ссылку?</b>\n\n'
            'Старая перестанет работать у всех, у кого она есть. На ваших устройствах VPN тоже выключится, '
            'пока вы не подключите их заново.',
        ),
        reply_markup=types.InlineKeyboardMarkup(
            inline_keyboard=[
                [icon_button('link', texts.t('CHANGE_LINK_YES', 'Да, сменить'), callback_data='change_link_yes')],
                [types.InlineKeyboardButton(text=texts.BACK, callback_data='subscription_manage_devices')],
            ]
        ),
        parse_mode='HTML',
    )
    await callback.answer()


async def change_link(callback: types.CallbackQuery, db_user: User, db: AsyncSession, state: FSMContext):
    context = await _context(callback, db_user, db, state)
    if not context:
        return
    texts = get_texts(db_user.language)
    if await RateLimitCache.is_rate_limited(db_user.telegram_id, 'change_link', 1, CHANGE_LINK_PAUSE):
        await callback.answer(
            texts.t('CHANGE_LINK_WAIT', 'Ссылку только что меняли. Ещё раз можно через 15 минут.'), show_alert=True
        )
        return
    if not await SubscriptionService().revoke_subscription(db, context[0]):
        await RateLimitCache.reset_rate_limit(db_user.telegram_id, 'change_link')
        await callback.answer(
            texts.t('CHANGE_LINK_FAILED', 'Не получилось, ссылка прежняя. Попробуйте через несколько минут.'),
            show_alert=True,
        )
        return
    sub_id = context[1]
    connect = f'subscription_connect:{sub_id}' if settings.is_multi_tariff_enabled() else 'subscription_connect'
    await callback.message.edit_text(
        texts.t(
            'CHANGE_LINK_DONE',
            '✅ <b>Ссылка новая</b>\n\nСтарая больше не работает. Подключите свои устройства заново.',
        ),
        reply_markup=types.InlineKeyboardMarkup(
            inline_keyboard=[
                [icon_button('connect', texts.t('MAIN_MENU_BTN_CONNECT', 'Подключиться'), callback_data=connect)],
                [types.InlineKeyboardButton(text=texts.BACK, callback_data='menu_subscription')],
            ]
        ),
        parse_mode='HTML',
    )
    await callback.answer()


def register_handlers(dp: Dispatcher) -> None:
    # reset_device_… are the buttons under messages sent before this screen was rewritten
    dp.callback_query.register(
        handle_device_management,
        F.data.in_({'subscription_manage_devices', 'subscription_reset_devices', 'confirm_reset_devices'}),
    )
    dp.callback_query.register(handle_device_management, F.data.regexp(r'^(devices_page_\d+|reset_device_\d+_\d+)$'))
    dp.callback_query.register(show_device, F.data.startswith('device:'))
    dp.callback_query.register(ask_device_name, F.data.startswith('device_name:'))
    dp.callback_query.register(reset_device_name, F.data.startswith('device_name_reset:'))
    dp.callback_query.register(disconnect_device, F.data.startswith('device_off:'))
    dp.callback_query.register(ask_change_link, F.data == 'change_link')
    dp.callback_query.register(change_link, F.data == 'change_link_yes')
    dp.message.register(save_device_name, SubscriptionStates.naming_device, F.text, ~F.text.startswith('/'))
