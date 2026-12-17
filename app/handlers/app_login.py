"""The bot's side of signing in to the Ulya app: «Нажмите число, которое видите в Ulya»."""

import html

import structlog
from aiogram import Bot, Dispatcher, F, types
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.crud.user import get_user_by_telegram_id
from app.database.models import User, UserStatus
from app.localization.texts import get_texts
from app.services.app_login_service import answer_attempt, open_attempt


logger = structlog.get_logger(__name__)


def _result_text(texts, result: str) -> str:
    if result == 'ok':
        return texts.t('APP_LOGIN_OK', '✅ <b>Вход подтверждён</b>\nВернитесь в Ulya.')
    if result == 'denied':
        return texts.t(
            'APP_LOGIN_DENIED',
            '❌ <b>Вход отменён</b>\nЕсли это были вы, начните в Ulya ещё раз. Если не вы, ничего не делайте.',
        )
    if result == 'too_many':
        return texts.t('APP_LOGIN_TOO_MANY', '⚠️ <b>Слишком много попыток входа</b>\nПопробуйте через час.')
    if result == 'closed':
        return texts.t('APP_LOGIN_CLOSED', '⚠️ <b>Аккаунт закрыт</b>\nНапишите в поддержку.')
    return texts.t('APP_LOGIN_EXPIRED', '⚠️ <b>Код для входа устарел</b>\nВозьмите в Ulya новый.')


async def ask_app_login(bot: Bot, user: User, attempt_id: str) -> None:
    """Ask the person to press the number from the app. The user is already registered."""
    texts = get_texts(user.language)
    attempt = await open_attempt(attempt_id, user.telegram_id) if user.status == UserStatus.ACTIVE.value else 'closed'
    if isinstance(attempt, str):
        await bot.send_message(user.telegram_id, _result_text(texts, attempt), parse_mode='HTML')
        return

    device = (
        texts.t('APP_LOGIN_ON_WINDOWS', 'на компьютере')
        if attempt['platform'] == 'windows'
        else texts.t('APP_LOGIN_ON_DEVICE', 'на {model}').format(model=html.escape(attempt['model']))
    )
    await bot.send_message(
        user.telegram_id,
        texts.t('APP_LOGIN_ASK', '🔐 <b>Входите в Ulya {device}?</b>\nНажмите число, которое видите в Ulya.').format(
            device=device
        ),
        reply_markup=types.InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    types.InlineKeyboardButton(text=str(n), callback_data=f'applogin:{attempt_id}:{n}')
                    for n in attempt['numbers']
                ],
                [
                    types.InlineKeyboardButton(
                        text=texts.t('APP_LOGIN_NOT_ME', 'Это не я'), callback_data=f'applogin:{attempt_id}:no'
                    )
                ],
            ]
        ),
        parse_mode='HTML',
    )


async def process_app_login(callback: types.CallbackQuery, db: AsyncSession) -> None:
    await callback.answer()
    if not isinstance(callback.message, types.Message):
        return
    _, attempt_id, pressed = callback.data.split(':', 2)
    user = await get_user_by_telegram_id(db, callback.from_user.id)
    if not user or user.status != UserStatus.ACTIVE.value:
        result = 'closed'
    else:
        number = int(pressed) if pressed.isdigit() else None
        result = await answer_attempt(attempt_id, number, callback.from_user.id, user.id)
    texts = get_texts(user.language if user else 'ru')
    await callback.message.edit_text(_result_text(texts, result), parse_mode='HTML')


def register_handlers(dp: Dispatcher) -> None:
    dp.callback_query.register(process_app_login, F.data.startswith('applogin:'))
