from pathlib import Path

import structlog
from aiogram import Dispatcher, F, types
from aiogram.types import FSInputFile

from app.config import settings
from app.database.models import User
from app.keyboards.inline import get_support_keyboard
from app.localization.texts import get_texts
from app.services.support_settings_service import SupportSettingsService
from app.utils.photo_message import edit_or_answer_photo


logger = structlog.get_logger(__name__)

# After the first upload Telegram gives a file_id: reuse it instead of uploading the video again.
_ios_guide_file_id: str | None = None


def support_screen(language: str) -> tuple[str, types.InlineKeyboardMarkup]:
    """The «Поддержка» screen; also the answer when the person types «поддержка»."""
    texts = get_texts(language)
    support_info = SupportSettingsService.get_support_info_text(language)
    site = settings.get_cabinet_home_url()
    if site and settings.is_support_tickets_enabled():
        # A way to reach us when Telegram does not open: tickets on the web cabinet.
        link = f'<a href="{site}">{site.split("://", 1)[-1]}</a>'
        support_info += '\n\n' + texts.t(
            'SUPPORT_NO_TELEGRAM', 'Если Telegram не открывается, пишите нам на сайте {site}'
        ).format(site=link)
    return support_info, get_support_keyboard(language)


async def show_support_info(callback: types.CallbackQuery, db_user: User):
    support_info, keyboard = support_screen(db_user.language)
    await edit_or_answer_photo(
        callback=callback,
        caption=support_info,
        keyboard=keyboard,
        parse_mode='HTML',
    )
    await callback.answer()


async def send_ios_happ_guide(callback: types.CallbackQuery, db_user: User):
    """The region-change video and text that support used to send by hand: Happ is not in the Russian App Store."""
    global _ios_guide_file_id
    from app.keyboards.main_menu import _is_support_enabled, write_support_button

    texts = get_texts(db_user.language)
    caption = texts.t(
        'IOS_HAPP_GUIDE_TEXT',
        '🍎 <b>В российском App Store Happ нет</b>\n'
        'Смените регион на Казахстан, шаги на видео.\n\n'
        'Регион потом можно вернуть, Happ останется.',
    )
    # In place of «если не получится, напишите нам»: the way to write is right under the video.
    keyboard = (
        types.InlineKeyboardMarkup(inline_keyboard=[[write_support_button(texts)]]) if _is_support_enabled() else None
    )
    media = settings.IOS_HAPP_GUIDE_MEDIA
    if media:
        if Path(media).is_file():
            media = _ios_guide_file_id or FSInputFile(media)
        sent = await callback.message.answer_animation(
            media, caption=caption, parse_mode='HTML', reply_markup=keyboard
        )
        if sent.animation:
            _ios_guide_file_id = sent.animation.file_id
    else:
        await callback.message.answer(caption, parse_mode='HTML', reply_markup=keyboard)
    await callback.answer()


def register_handlers(dp: Dispatcher):
    dp.callback_query.register(show_support_info, F.data == 'menu_support')
    dp.callback_query.register(send_ios_happ_guide, F.data == 'ios_happ_guide')
