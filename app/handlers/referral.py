import hashlib
import json
from html import escape as html_escape
from pathlib import Path
from urllib.parse import quote, urlencode

import qrcode
import structlog
from aiogram import Dispatcher, F, types
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.context import FSMContext
from aiogram.types import FSInputFile
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database.models import User
from app.keyboards.inline import get_referral_keyboard
from app.localization.texts import get_texts
from app.services import gift_bag_service
from app.services.admin_notification_service import AdminNotificationService, NotificationCategory
from app.services.referral_withdrawal_service import referral_withdrawal_service
from app.states import ReferralWithdrawalStates
from app.utils.formatters import format_days_ago
from app.utils.photo_message import edit_or_answer_photo
from app.utils.user_utils import (
    get_detailed_referral_list,
    get_effective_referral_commission_percent,
    get_referral_analytics,
    get_user_referral_summary,
)


logger = structlog.get_logger(__name__)


def _referral_share_text(texts) -> str:
    """The invite in the user's own voice: the brand, why it is worth it, the friend's bonus if there is one."""
    if settings.REFERRAL_FIRST_TOPUP_BONUS_KOPEKS > 0:
        return texts.t(
            'REFERRAL_SHARE_TEXT_BONUS',
            'Пользуюсь Ulya VPN, у них есть отдельные серверы для мобильного интернета. '
            'Можно попробовать бесплатно, а по моей ссылке при первом пополнении от {min} тебе добавят ещё {bonus}.',
        ).format(
            bonus=texts.format_price(settings.REFERRAL_FIRST_TOPUP_BONUS_KOPEKS),
            # The bonus comes only with a top-up from this amount (referral_service), so the invite names it.
            min=texts.format_price(settings.REFERRAL_MINIMUM_TOPUP_KOPEKS),
        )
    return texts.t(
        'REFERRAL_SHARE_TEXT',
        'Пользуюсь Ulya VPN, у них есть отдельные серверы для мобильного интернета. Можно попробовать бесплатно.',
    )


def build_referral_share_url(texts, referral_link: str | None) -> str | None:
    """A t.me/share link that opens Telegram's chat picker with the invite ready to send."""
    if not referral_link:
        return None
    share_text = _referral_share_text(texts)
    return 'https://t.me/share/url?' + urlencode({'url': referral_link, 'text': share_text}, quote_via=quote)


def _referral_exchange_text(texts, db_user: User) -> str:
    """What the friend gets and what the user gets, one short line each, from the real settings."""
    friend = ''
    if settings.REFERRAL_FIRST_TOPUP_BONUS_KOPEKS > 0:
        friend = texts.t(
            'REFERRAL_EXCHANGE_FRIEND',
            '🎁 Другу: {bonus} к первому пополнению от {minimum}',
        ).format(
            bonus=texts.format_price(settings.REFERRAL_FIRST_TOPUP_BONUS_KOPEKS),
            minimum=texts.format_price(settings.REFERRAL_MINIMUM_TOPUP_KOPEKS),
        )

    rewards: list[str] = []
    if settings.REFERRAL_INVITER_BONUS_KOPEKS > 0:
        rewards.append(
            texts.t('REFERRAL_EXCHANGE_INVITER_BONUS', '{bonus} за его первое пополнение').format(
                bonus=texts.format_price(settings.REFERRAL_INVITER_BONUS_KOPEKS)
            )
        )
    percent = get_effective_referral_commission_percent(db_user)
    if percent and percent > 0:
        if settings.REFERRAL_MAX_COMMISSION_PAYMENTS > 0:
            rewards.append(
                texts.t('REFERRAL_EXCHANGE_COMMISSION_LIMITED', '{percent}% с первых {max_payments} его оплат').format(
                    percent=percent, max_payments=settings.REFERRAL_MAX_COMMISSION_PAYMENTS
                )
            )
        else:
            rewards.append(
                texts.t('REFERRAL_EXCHANGE_COMMISSION', '{percent}% со всех его оплат').format(percent=percent)
            )

    lines = [friend] if friend else []
    if rewards:
        lines.append(
            texts.t('REFERRAL_EXCHANGE_YOU', '💰 Вам: {rewards}').format(
                rewards=texts.t('REFERRAL_EXCHANGE_AND', ' и ').join(rewards)
            )
        )
        lines.append(texts.t('REFERRAL_EXCHANGE_SPEND', '🪙 Бонусы можно потратить на подписку'))
    if not lines:
        return texts.t('REFERRAL_EXCHANGE_NONE', 'Поделитесь ссылкой с теми, кому тоже нужен рабочий VPN.')
    return '\n'.join(lines)


async def show_referral_info(callback: types.CallbackQuery, db_user: User, db: AsyncSession):
    """«Пригласить друга»: the exchange first, then the link. Statistics live behind «Доход»."""
    from app.utils.formatters import format_friends_count

    texts = get_texts(db_user.language)
    if not settings.is_referral_program_enabled():
        await callback.answer(texts.t('REFERRAL_PROGRAM_DISABLED', 'Приглашения сейчас недоступны'), show_alert=True)
        return

    if not db_user.referral_code:
        await callback.answer(
            texts.t('REFERRAL_CODE_NOT_ASSIGNED', 'Ссылка-приглашение ещё не готова. Попробуйте через минуту.'),
            show_alert=True,
        )
        return

    summary = await get_user_referral_summary(db, db_user.id)

    me = await callback.bot.get_me()
    bot_username = me.username
    bot_referral_link = settings.get_bot_referral_link(db_user.referral_code, bot_username)

    # Short blocks with air between them: what you get, your progress, your link.
    lines = [
        texts.t('REFERRAL_PROGRAM_TITLE', '🤝 <b>Пригласить друга</b>'),
        '',
        _referral_exchange_text(texts, db_user),
    ]

    invited = int(summary.get('invited_count') or 0)
    if invited > 0:
        earned = int(summary.get('total_earned_kopeks') or 0)
        friends = format_friends_count(invited, texts.language)
        if earned > 0:
            progress = texts.t('REFERRAL_PROGRESS_EARNED', '👥 Вы уже привели {friends} и получили {amount}.').format(
                friends=friends, amount=texts.format_price(earned)
            )
        else:
            progress = texts.t('REFERRAL_PROGRESS', '👥 Вы уже привели {friends}.').format(friends=friends)
        lines.append('\n' + progress)

    # One link, into the bot: two made people choose. The site link lives on «Доход».
    link_block = texts.t('REFERRAL_LINK_TITLE', '🔗 Нажмите на ссылку, чтобы скопировать её:') + (
        f'\n<code>{html_escape(bot_referral_link)}</code>'
    )
    lines.append('\n' + link_block)

    await edit_or_answer_photo(
        callback,
        '\n'.join(lines),
        get_referral_keyboard(
            db_user.language,
            share_url=build_referral_share_url(texts, bot_referral_link),
            # The card needs inline mode, switched on in BotFather; until then the button shares the link.
            inline_share=bool(me.supports_inline_queries),
            extra_button=gift_bag_service.throw_button()
            if await gift_bag_service.has_open_bag(db, db_user.id)
            else None,
        ),
    )
    await callback.answer()


async def _free_trial_days(db: AsyncSession) -> int | None:
    """The free trial a friend from Telegram would get, or None when there is none to promise."""
    if settings.is_trial_disabled_for_user('telegram') or settings.is_trial_paid_activation_enabled():
        return None
    try:
        from app.services.trial_activation_service import get_trial_params

        return (await get_trial_params(db)).days or None
    except Exception as error:
        logger.debug('Не удалось узнать длину бесплатной подписки для приглашения', error=error)
        return None


def _invite_card(texts, link: str, days: int | None) -> types.InlineQueryResultArticle:
    """The invite a friend gets as a card: what it gives first, then the trial and the bonus, a button into the bot.

    It goes out from the sender's name, so it does not speak for them («пользуюсь»):
    the sender's name over the message is the friend's reason to trust it.
    """
    from app.utils.formatters import format_days_declension

    period = format_days_declension(days, texts.language) if days else ''
    bonus = settings.REFERRAL_FIRST_TOPUP_BONUS_KOPEKS
    bonus_text = texts.format_price(bonus) if bonus > 0 else ''

    facts = []
    if days:
        facts.append(texts.t('REFERRAL_CARD_TRIAL', '✓ {days} бесплатно, чтобы проверить VPN на своём операторе').format(days=period))
    if bonus_text:
        # The bonus comes only with a first top-up from this amount (referral_service).
        facts.append(
            texts.t(
                'REFERRAL_CARD_BONUS', '✓ Если понравится, за первое пополнение от {min} добавят ещё {bonus}'
            ).format(min=texts.format_price(settings.REFERRAL_MINIMUM_TOPUP_KOPEKS), bonus=bonus_text)
        )
    text = texts.t(
        'REFERRAL_CARD_TEXT',
        '<b>Телефон вне дома работает как дома</b>\nУ Ulya VPN есть отдельные серверы для мобильного интернета.',
    )
    if facts:
        text += '\n\n' + '\n'.join(facts)

    if days and bonus_text:
        description = texts.t('REFERRAL_CARD_DESCRIPTION', 'Другу {days} бесплатно и {bonus} к первому пополнению')
    elif days:
        description = texts.t('REFERRAL_CARD_DESCRIPTION_TRIAL', 'Другу {days} бесплатно')
    elif bonus_text:
        description = texts.t('REFERRAL_CARD_DESCRIPTION_BONUS', 'Другу {bonus} к первому пополнению')
    else:
        description = ''

    if days:
        button = texts.t('REFERRAL_CARD_BUTTON', '🎁 Попробовать бесплатно')
    else:
        button = texts.t('REFERRAL_CARD_BUTTON_OPEN', 'Открыть Ulya VPN')
    return types.InlineQueryResultArticle(
        id='referral_invite',
        title=texts.t('REFERRAL_CARD_TITLE', 'Приглашение в Ulya VPN'),
        description=description.format(days=period, bonus=bonus_text),
        input_message_content=types.InputTextMessageContent(
            message_text=text,
            parse_mode='HTML',
            link_preview_options=types.LinkPreviewOptions(is_disabled=True),
        ),
        reply_markup=types.InlineKeyboardMarkup(inline_keyboard=[[types.InlineKeyboardButton(text=button, url=link)]]),
    )


async def answer_invite_inline_query(inline_query: types.InlineQuery):
    """«Пригласить друга» in any chat: the card with the sender's own referral link.

    Inline queries pass none of the bot's middlewares, so the user is read here.
    """
    from app.database.crud.user import get_user_by_telegram_id
    from app.database.database import AsyncSessionLocal

    # «Мешок»: the owner's bag as it is now, so nothing is cached. An empty or closed one gives way to the invite.
    if inline_query.query.strip().lower() == gift_bag_service.INLINE_QUERY:
        bag_card = await gift_bag_service.inline_card(inline_query.bot, inline_query.from_user.id)
        if bag_card:
            await inline_query.answer([bag_card], cache_time=0, is_personal=True)
            return

    if not settings.is_referral_program_enabled():
        await inline_query.answer([], cache_time=60, is_personal=True)
        return
    async with AsyncSessionLocal() as db:
        user = await get_user_by_telegram_id(db, inline_query.from_user.id)
        days = await _free_trial_days(db) if user and user.referral_code else None
    if not user or not user.referral_code:
        await inline_query.answer([], cache_time=10, is_personal=True)
        return

    texts = get_texts(user.language)
    bot_username = (await inline_query.bot.get_me()).username
    link = settings.get_bot_referral_link(user.referral_code, bot_username)
    await inline_query.answer([_invite_card(texts, link, days)], cache_time=60, is_personal=True)


def _referral_details_text(texts, summary: dict) -> str:
    """The full statistics that used to open «Пригласить друга»; now on the «Доход» screen."""
    referral_text = (
        texts.t('REFERRAL_STATS_HEADER', '📊 <b>Ваша статистика:</b>')
        + '\n'
        + texts.t(
            'REFERRAL_STATS_INVITED',
            '• Приглашено пользователей: <b>{count}</b>',
        ).format(count=summary['invited_count'])
        + '\n'
        + texts.t(
            'REFERRAL_STATS_FIRST_TOPUPS',
            '• Сделали первое пополнение: <b>{count}</b>',
        ).format(count=summary['paid_referrals_count'])
        + '\n'
        + texts.t(
            'REFERRAL_STATS_ACTIVE',
            '• Активных рефералов: <b>{count}</b>',
        ).format(count=summary['active_referrals_count'])
        + '\n'
        + texts.t(
            'REFERRAL_STATS_CONVERSION',
            '• Конверсия: <b>{rate}%</b>',
        ).format(rate=summary['conversion_rate'])
        + '\n'
        + texts.t(
            'REFERRAL_STATS_TOTAL_EARNED',
            '• Заработано всего: <b>{amount}</b>',
        ).format(amount=texts.format_price(summary['total_earned_kopeks']))
        + '\n'
        + texts.t(
            'REFERRAL_STATS_MONTH_EARNED',
            '• За последний месяц: <b>{amount}</b>',
        ).format(amount=texts.format_price(summary['month_earned_kopeks']))
        + '\n\n'
    )

    if summary['recent_earnings']:
        meaningful_earnings = [earning for earning in summary['recent_earnings'][:5] if earning['amount_kopeks'] > 0]

        if meaningful_earnings:
            referral_text += (
                texts.t(
                    'REFERRAL_RECENT_EARNINGS_HEADER',
                    '💰 <b>Последние начисления:</b>',
                )
                + '\n'
            )
            for earning in meaningful_earnings[:3]:
                reason_text = {
                    'referral_first_topup': texts.t(
                        'REFERRAL_EARNING_REASON_FIRST_TOPUP',
                        '🎉 Первое пополнение',
                    ),
                    'referral_commission_topup': texts.t(
                        'REFERRAL_EARNING_REASON_COMMISSION_TOPUP',
                        '💰 Комиссия с пополнения',
                    ),
                    'referral_commission': texts.t(
                        'REFERRAL_EARNING_REASON_COMMISSION_PURCHASE',
                        '💰 Комиссия с покупки',
                    ),
                }.get(earning['reason'], earning['reason'])

                referral_text += (
                    texts.t(
                        'REFERRAL_RECENT_EARNINGS_ITEM',
                        '• {reason}: <b>{amount}</b> от {referral_name}',
                    ).format(
                        reason=reason_text,
                        amount=texts.format_price(earning['amount_kopeks']),
                        referral_name=html_escape(str(earning['referral_name'] or '')),
                    )
                    + '\n'
                )
            referral_text += '\n'

    if summary['earnings_by_type']:
        referral_text += (
            texts.t(
                'REFERRAL_EARNINGS_BY_TYPE_HEADER',
                '📈 <b>Доходы по типам:</b>',
            )
            + '\n'
        )

        if 'referral_first_topup' in summary['earnings_by_type']:
            data = summary['earnings_by_type']['referral_first_topup']
            if data['total_amount_kopeks'] > 0:
                referral_text += (
                    texts.t(
                        'REFERRAL_EARNINGS_FIRST_TOPUPS',
                        '• Бонусы за первые пополнения: <b>{count}</b> ({amount})',
                    ).format(
                        count=data['count'],
                        amount=texts.format_price(data['total_amount_kopeks']),
                    )
                    + '\n'
                )

        if 'referral_commission_topup' in summary['earnings_by_type']:
            data = summary['earnings_by_type']['referral_commission_topup']
            if data['total_amount_kopeks'] > 0:
                referral_text += (
                    texts.t(
                        'REFERRAL_EARNINGS_TOPUPS',
                        '• Комиссии с пополнений: <b>{count}</b> ({amount})',
                    ).format(
                        count=data['count'],
                        amount=texts.format_price(data['total_amount_kopeks']),
                    )
                    + '\n'
                )

        if 'referral_commission' in summary['earnings_by_type']:
            data = summary['earnings_by_type']['referral_commission']
            if data['total_amount_kopeks'] > 0:
                referral_text += (
                    texts.t(
                        'REFERRAL_EARNINGS_PURCHASES',
                        '• Комиссии с покупок: <b>{count}</b> ({amount})',
                    ).format(
                        count=data['count'],
                        amount=texts.format_price(data['total_amount_kopeks']),
                    )
                    + '\n'
                )

        referral_text += '\n'

    return referral_text


async def show_referral_qr(
    callback: types.CallbackQuery,
    db_user: User,
):
    texts = get_texts(db_user.language)

    if not db_user.referral_code:
        await callback.answer(
            texts.t('REFERRAL_CODE_NOT_ASSIGNED', 'Ссылка-приглашение ещё не готова. Попробуйте через минуту.'),
            show_alert=True,
        )
        return

    await callback.answer()

    bot_username = (await callback.bot.get_me()).username
    bot_referral_link = settings.get_bot_referral_link(db_user.referral_code, bot_username)

    qr_dir = Path('data') / 'referral_qr'
    qr_dir.mkdir(parents=True, exist_ok=True)

    link_hash = hashlib.md5(bot_referral_link.encode()).hexdigest()[:8]
    file_path = qr_dir / f'{db_user.id}_{link_hash}.png'
    if not file_path.exists():
        img = qrcode.make(bot_referral_link)
        img.save(file_path)

    photo = FSInputFile(file_path)
    keyboard = types.InlineKeyboardMarkup(
        inline_keyboard=[[types.InlineKeyboardButton(text=texts.BACK, callback_data='menu_referrals')]]
    )

    caption = texts.t(
        'REFERRAL_QR_BOT_LINK',
        '🤖 Ссылка на бота:\n{link}',
    ).format(link=bot_referral_link)

    cabinet_referral_link = settings.get_cabinet_referral_link(db_user.referral_code)
    if cabinet_referral_link:
        caption += '\n\n' + texts.t(
            'REFERRAL_QR_CABINET_LINK',
            '🌐 Ссылка на кабинет:\n{link}',
        ).format(link=cabinet_referral_link)

    try:
        await callback.message.edit_media(
            types.InputMediaPhoto(media=photo, caption=caption),
            reply_markup=keyboard,
        )
    except TelegramBadRequest:
        await callback.message.delete()
        await callback.message.answer_photo(
            photo,
            caption=caption,
            reply_markup=keyboard,
        )


async def show_detailed_referral_list(callback: types.CallbackQuery, db_user: User, db: AsyncSession, page: int = 1):
    texts = get_texts(db_user.language)

    referrals_data = await get_detailed_referral_list(db, db_user.id, limit=10, offset=(page - 1) * 10)

    if not referrals_data['referrals']:
        await edit_or_answer_photo(
            callback,
            texts.t(
                'REFERRAL_LIST_EMPTY',
                '📋 Вы пока никого не пригласили.\n\nПоделитесь ссылкой-приглашением, чтобы начать зарабатывать.',
            ),
            types.InlineKeyboardMarkup(
                inline_keyboard=[[types.InlineKeyboardButton(text=texts.BACK, callback_data='menu_referrals')]]
            ),
            parse_mode=None,
        )
        await callback.answer()
        return

    text = (
        texts.t(
            'REFERRAL_LIST_HEADER',
            '👥 <b>Приглашённые друзья</b>, страница {current} из {total}',
        ).format(
            current=referrals_data['current_page'],
            total=referrals_data['total_pages'],
        )
        + '\n\n'
    )

    for i, referral in enumerate(referrals_data['referrals'], 1):
        status_emoji = '🟢' if referral['status'] == 'active' else '🔴'

        topup_emoji = '💰' if referral['has_made_first_topup'] else '⏳'

        text += (
            texts.t(
                'REFERRAL_LIST_ITEM_HEADER',
                '{index}. {status} <b>{name}</b>',
            ).format(index=i, status=status_emoji, name=html_escape(str(referral['full_name'] or '')))
            + '\n'
        )
        text += (
            texts.t(
                'REFERRAL_LIST_ITEM_TOPUPS',
                '   {emoji} Пополнений: {count}',
            ).format(emoji=topup_emoji, count=referral['topups_count'])
            + '\n'
        )
        text += (
            texts.t(
                'REFERRAL_LIST_ITEM_EARNED',
                '   💎 Заработано с него: {amount}',
            ).format(amount=texts.format_price(referral['total_earned_kopeks']))
            + '\n'
        )
        text += (
            texts.t(
                'REFERRAL_LIST_ITEM_REGISTERED',
                '   📅 Регистрация: {days}',
            ).format(days=format_days_ago(referral['days_since_registration'], db_user.language))
            + '\n'
        )

        if referral['days_since_activity'] is not None:
            text += (
                texts.t(
                    'REFERRAL_LIST_ITEM_ACTIVITY',
                    '   🕐 Активность: {days}',
                ).format(days=format_days_ago(referral['days_since_activity'], db_user.language))
                + '\n'
            )
        else:
            text += (
                texts.t(
                    'REFERRAL_LIST_ITEM_ACTIVITY_LONG_AGO',
                    '   🕐 Активность: давно',
                )
                + '\n'
            )

        text += '\n'

    keyboard = []
    nav_buttons = []

    if referrals_data['has_prev']:
        nav_buttons.append(
            types.InlineKeyboardButton(
                text=texts.t('REFERRAL_LIST_PREV_PAGE', '⬅️ Назад'), callback_data=f'referral_list_page_{page - 1}'
            )
        )

    if referrals_data['has_next']:
        nav_buttons.append(
            types.InlineKeyboardButton(
                text=texts.t('REFERRAL_LIST_NEXT_PAGE', 'Вперед ➡️'), callback_data=f'referral_list_page_{page + 1}'
            )
        )

    if nav_buttons:
        keyboard.append(nav_buttons)

    keyboard.append([types.InlineKeyboardButton(text=texts.BACK, callback_data='menu_referrals')])

    await edit_or_answer_photo(
        callback,
        text,
        types.InlineKeyboardMarkup(inline_keyboard=keyboard),
    )
    await callback.answer()


async def show_referral_analytics(callback: types.CallbackQuery, db_user: User, db: AsyncSession):
    texts = get_texts(db_user.language)

    analytics = await get_referral_analytics(db, db_user.id)
    summary = await get_user_referral_summary(db, db_user.id)

    text = texts.t('REFERRAL_ANALYTICS_TITLE', '📊 <b>Доход от друзей</b>') + '\n\n'
    text += _referral_details_text(texts, summary)

    text += (
        texts.t(
            'REFERRAL_ANALYTICS_EARNINGS_HEADER',
            '💰 <b>Доходы по периодам:</b>',
        )
        + '\n'
    )
    text += (
        texts.t(
            'REFERRAL_ANALYTICS_EARNINGS_TODAY',
            '• Сегодня: {amount}',
        ).format(amount=texts.format_price(analytics['earnings_by_period']['today']))
        + '\n'
    )
    text += (
        texts.t(
            'REFERRAL_ANALYTICS_EARNINGS_WEEK',
            '• За неделю: {amount}',
        ).format(amount=texts.format_price(analytics['earnings_by_period']['week']))
        + '\n'
    )
    text += (
        texts.t(
            'REFERRAL_ANALYTICS_EARNINGS_MONTH',
            '• За месяц: {amount}',
        ).format(amount=texts.format_price(analytics['earnings_by_period']['month']))
        + '\n'
    )
    text += (
        texts.t(
            'REFERRAL_ANALYTICS_EARNINGS_QUARTER',
            '• За квартал: {amount}',
        ).format(amount=texts.format_price(analytics['earnings_by_period']['quarter']))
        + '\n\n'
    )

    if analytics['top_referrals']:
        text += (
            texts.t(
                'REFERRAL_ANALYTICS_TOP_TITLE',
                '🏆 <b>Топ-{count} рефералов:</b>',
            ).format(count=len(analytics['top_referrals']))
            + '\n'
        )
        for i, ref in enumerate(analytics['top_referrals'], 1):
            text += (
                texts.t(
                    'REFERRAL_ANALYTICS_TOP_ITEM',
                    '{index}. {name}: {amount} ({count} начислений)',
                ).format(
                    index=i,
                    name=html_escape(str(ref['referral_name'] or '')),
                    amount=texts.format_price(ref['total_earned_kopeks']),
                    count=ref['earnings_count'],
                )
                + '\n'
            )
        text += '\n'

    cabinet_referral_link = settings.get_cabinet_referral_link(db_user.referral_code) if db_user.referral_code else None
    if cabinet_referral_link:
        text += (
            texts.t('REFERRAL_CABINET_LINK_TITLE', '🌐 <b>Ссылка на сайт</b>')
            + f'\n<code>{html_escape(cabinet_referral_link)}</code>'
        )

    await edit_or_answer_photo(
        callback,
        text,
        types.InlineKeyboardMarkup(
            inline_keyboard=[[types.InlineKeyboardButton(text=texts.BACK, callback_data='menu_referrals')]]
        ),
    )
    await callback.answer()


async def create_invite_message(callback: types.CallbackQuery, db_user: User):
    texts = get_texts(db_user.language)

    if not db_user.referral_code:
        await callback.answer(
            texts.t('REFERRAL_CODE_NOT_ASSIGNED', 'Ссылка-приглашение ещё не готова. Попробуйте через минуту.'),
            show_alert=True,
        )
        return

    bot_username = (await callback.bot.get_me()).username
    bot_referral_link = settings.get_bot_referral_link(db_user.referral_code, bot_username)
    cabinet_referral_link = settings.get_cabinet_referral_link(db_user.referral_code)

    cabinet_block = ''
    if cabinet_referral_link:
        cabinet_block = f'\n\n🌐 {cabinet_referral_link}'

    invite_text = f'{_referral_share_text(texts)}\n\n{bot_referral_link}{cabinet_block}'

    keyboard = types.InlineKeyboardMarkup(
        inline_keyboard=[
            [types.InlineKeyboardButton(text=texts.BACK, callback_data='menu_referrals')],
        ]
    )

    await edit_or_answer_photo(
        callback,
        (
            texts.t('REFERRAL_INVITE_CREATED_TITLE', '📝 <b>Приглашение готово</b>')
            + '\n'
            + texts.t(
                'REFERRAL_INVITE_CREATED_INSTRUCTION',
                'Нажмите на текст, чтобы скопировать, и отправьте другу.',
            )
            + '\n\n'
            f'<blockquote><code>{html_escape(invite_text)}</code></blockquote>'
        ),
        keyboard,
    )
    await callback.answer()


async def show_withdrawal_info(callback: types.CallbackQuery, db_user: User, db: AsyncSession, state: FSMContext):
    """Показывает информацию о выводе реферального баланса."""
    texts = get_texts(db_user.language)

    if not settings.is_referral_withdrawal_enabled():
        await callback.answer(texts.t('REFERRAL_WITHDRAWAL_DISABLED', 'Функция вывода отключена'), show_alert=True)
        return

    # Получаем детальную статистику баланса
    stats = await referral_withdrawal_service.get_referral_balance_stats(db, db_user.id)
    min_amount = settings.REFERRAL_WITHDRAWAL_MIN_AMOUNT_KOPEKS
    cooldown_days = settings.REFERRAL_WITHDRAWAL_COOLDOWN_DAYS

    # Проверяем возможность вывода
    can_request, reason, _stats = await referral_withdrawal_service.can_request_withdrawal(db, db_user.id)

    text = texts.t('REFERRAL_WITHDRAWAL_TITLE', '💸 <b>Вывод дохода от друзей</b>') + '\n\n'

    # Показываем детальную статистику
    text += referral_withdrawal_service.format_balance_stats_for_user(stats, texts)
    text += '\n'

    text += (
        texts.t('REFERRAL_WITHDRAWAL_MIN_AMOUNT', '📊 Минимальная сумма: <b>{amount}</b>').format(
            amount=texts.format_price(min_amount)
        )
        + '\n'
    )
    text += (
        texts.t('REFERRAL_WITHDRAWAL_COOLDOWN', '⏱ Частота вывода: раз в <b>{days}</b> дней').format(days=cooldown_days)
        + '\n\n'
    )

    keyboard = []

    if can_request:
        text += texts.t('REFERRAL_WITHDRAWAL_READY', '✅ Вы можете запросить вывод средств') + '\n'
        keyboard.append(
            [
                types.InlineKeyboardButton(
                    text=texts.t('REFERRAL_WITHDRAWAL_REQUEST_BUTTON', '📝 Оформить заявку'),
                    callback_data='referral_withdrawal_start',
                )
            ]
        )
    else:
        text += f'❌ {html_escape(str(reason))}\n'

    keyboard.append([types.InlineKeyboardButton(text=texts.BACK, callback_data='menu_referrals')])

    await edit_or_answer_photo(callback, text, types.InlineKeyboardMarkup(inline_keyboard=keyboard))
    await callback.answer()


async def start_withdrawal_request(callback: types.CallbackQuery, db_user: User, db: AsyncSession, state: FSMContext):
    """Начинает процесс оформления заявки на вывод."""
    texts = get_texts(db_user.language)

    # Повторная проверка
    can_request, reason, wd_stats = await referral_withdrawal_service.can_request_withdrawal(db, db_user.id)
    if not can_request:
        await callback.answer(reason, show_alert=True)
        return

    available = wd_stats.get('available_total', 0) if wd_stats else 0

    # Сохраняем доступный баланс в состоянии
    await state.update_data(available_balance=available)
    await state.set_state(ReferralWithdrawalStates.waiting_for_amount)

    text = texts.t(
        'REFERRAL_WITHDRAWAL_ENTER_AMOUNT', '💸 Введите сумму для вывода в рублях\n\nДоступно: <b>{amount}</b>'
    ).format(amount=texts.format_price(available))

    keyboard = types.InlineKeyboardMarkup(
        inline_keyboard=[
            [
                types.InlineKeyboardButton(
                    text=texts.t('REFERRAL_WITHDRAWAL_ALL', f'Вывести всё ({available / 100:.0f}₽)'),
                    callback_data=f'referral_withdrawal_amount_{available}',
                )
            ],
            [
                types.InlineKeyboardButton(
                    text=texts.t('CANCEL', '❌ Отмена'), callback_data='referral_withdrawal_cancel'
                )
            ],
        ]
    )

    await edit_or_answer_photo(callback, text, keyboard)
    await callback.answer()


async def process_withdrawal_amount(message: types.Message, db_user: User, db: AsyncSession, state: FSMContext):
    """Обрабатывает ввод суммы для вывода."""
    texts = get_texts(db_user.language)
    data = await state.get_data()
    available = data.get('available_balance', 0)

    try:
        # Парсим сумму (в рублях)
        amount_text = message.text.strip().replace(',', '.').replace('₽', '').replace(' ', '')
        amount_rubles = float(amount_text)
        amount_kopeks = int(amount_rubles * 100)

        if amount_kopeks <= 0:
            await message.answer(texts.t('REFERRAL_WITHDRAWAL_INVALID_AMOUNT', '❌ Введите положительную сумму'))
            return

        min_amount = settings.REFERRAL_WITHDRAWAL_MIN_AMOUNT_KOPEKS
        if amount_kopeks < min_amount:
            await message.answer(
                texts.t('REFERRAL_WITHDRAWAL_MIN_ERROR', '❌ Минимальная сумма: {amount}').format(
                    amount=texts.format_price(min_amount)
                )
            )
            return

        if amount_kopeks > available:
            await message.answer(
                texts.t('REFERRAL_WITHDRAWAL_INSUFFICIENT', '❌ Недостаточно средств. Доступно: {amount}').format(
                    amount=texts.format_price(available)
                )
            )
            return

        # Сохраняем сумму и переходим к вводу реквизитов
        await state.update_data(withdrawal_amount=amount_kopeks)
        await state.set_state(ReferralWithdrawalStates.waiting_for_payment_details)

        text = texts.t(
            'REFERRAL_WITHDRAWAL_ENTER_DETAILS',
            '💳 Введите реквизиты для перевода:\n\nНапример:\n• СБП: +7 999 123-45-67 (Сбербанк)',
        )

        keyboard = types.InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    types.InlineKeyboardButton(
                        text=texts.t('CANCEL', '❌ Отмена'), callback_data='referral_withdrawal_cancel'
                    )
                ]
            ]
        )

        await message.answer(text, reply_markup=keyboard)

    except ValueError:
        await message.answer(texts.t('REFERRAL_WITHDRAWAL_INVALID_AMOUNT', '❌ Введите корректную сумму'))


async def process_withdrawal_amount_callback(
    callback: types.CallbackQuery, db_user: User, db: AsyncSession, state: FSMContext
):
    """Обрабатывает выбор суммы для вывода через кнопку."""
    texts = get_texts(db_user.language)

    # Получаем сумму из callback_data
    amount_kopeks = int(callback.data.split('_')[-1])

    # Сохраняем сумму и переходим к вводу реквизитов
    await state.update_data(withdrawal_amount=amount_kopeks)
    await state.set_state(ReferralWithdrawalStates.waiting_for_payment_details)

    text = texts.t(
        'REFERRAL_WITHDRAWAL_ENTER_DETAILS',
        '💳 Введите реквизиты для перевода:\n\nНапример:\n• СБП: +7 999 123-45-67 (Сбербанк)',
    )

    keyboard = types.InlineKeyboardMarkup(
        inline_keyboard=[
            [
                types.InlineKeyboardButton(
                    text=texts.t('CANCEL', '❌ Отмена'), callback_data='referral_withdrawal_cancel'
                )
            ]
        ]
    )

    await edit_or_answer_photo(callback, text, keyboard)
    await callback.answer()


async def process_payment_details(message: types.Message, db_user: User, db: AsyncSession, state: FSMContext):
    """Обрабатывает ввод реквизитов и показывает подтверждение."""
    texts = get_texts(db_user.language)
    data = await state.get_data()
    amount_kopeks = data.get('withdrawal_amount', 0)
    payment_details = message.text.strip()

    if len(payment_details) < 10:
        await message.answer(texts.t('REFERRAL_WITHDRAWAL_DETAILS_TOO_SHORT', '❌ Реквизиты слишком короткие'))
        return

    # Сохраняем реквизиты
    await state.update_data(payment_details=payment_details)
    await state.set_state(ReferralWithdrawalStates.confirming)

    text = texts.t('REFERRAL_WITHDRAWAL_CONFIRM_TITLE', '📋 <b>Подтверждение заявки</b>') + '\n\n'
    text += (
        texts.t('REFERRAL_WITHDRAWAL_CONFIRM_AMOUNT', '💰 Сумма: <b>{amount}</b>').format(
            amount=texts.format_price(amount_kopeks)
        )
        + '\n\n'
    )
    text += (
        texts.t('REFERRAL_WITHDRAWAL_CONFIRM_DETAILS', '💳 Реквизиты:\n<code>{details}</code>').format(
            details=html_escape(payment_details)
        )
        + '\n\n'
    )
    text += texts.t('REFERRAL_WITHDRAWAL_CONFIRM_WARNING', '⚠️ После отправки заявка будет рассмотрена администрацией')

    keyboard = types.InlineKeyboardMarkup(
        inline_keyboard=[
            [
                types.InlineKeyboardButton(
                    text=texts.t('REFERRAL_WITHDRAWAL_CONFIRM_BUTTON', '✅ Подтвердить'),
                    callback_data='referral_withdrawal_confirm',
                )
            ],
            [
                types.InlineKeyboardButton(
                    text=texts.t('CANCEL', '❌ Отмена'), callback_data='referral_withdrawal_cancel'
                )
            ],
        ]
    )

    await message.answer(text, reply_markup=keyboard)


async def confirm_withdrawal_request(callback: types.CallbackQuery, db_user: User, db: AsyncSession, state: FSMContext):
    """Подтверждает и создаёт заявку на вывод."""
    texts = get_texts(db_user.language)
    data = await state.get_data()
    amount_kopeks = data.get('withdrawal_amount', 0)
    payment_details = data.get('payment_details', '')

    await state.clear()

    # Создаём заявку
    request, error = await referral_withdrawal_service.create_withdrawal_request(
        db, db_user.id, amount_kopeks, payment_details
    )

    if error:
        await callback.answer(f'❌ {error}', show_alert=True)
        return

    # Отправляем уведомление админам
    analysis = json.loads(request.risk_analysis) if request.risk_analysis else {}

    user_id_display = html_escape(str(db_user.telegram_id or db_user.email or f'#{db_user.id}'))
    safe_name = html_escape(db_user.full_name or 'Без имени')
    safe_details = html_escape(payment_details)
    admin_text = f"""
🔔 <b>Новая заявка на вывод #{request.id}</b>

👤 Пользователь: {safe_name}
🆔 ID: <code>{user_id_display}</code>
💰 Сумма: <b>{amount_kopeks / 100:.0f}₽</b>

💳 Реквизиты:
<code>{safe_details}</code>

{referral_withdrawal_service.format_analysis_for_admin(analysis)}
"""

    # Формируем клавиатуру - кнопка профиля только для Telegram-пользователей
    keyboard_rows = [
        [
            types.InlineKeyboardButton(text='✅ Одобрить', callback_data=f'admin_withdrawal_approve_{request.id}'),
            types.InlineKeyboardButton(text='❌ Отклонить', callback_data=f'admin_withdrawal_reject_{request.id}'),
        ]
    ]
    if db_user.telegram_id:
        keyboard_rows.append(
            [
                types.InlineKeyboardButton(
                    text='👤 Профиль пользователя', callback_data=f'admin_user_{db_user.telegram_id}'
                )
            ]
        )
    admin_keyboard = types.InlineKeyboardMarkup(inline_keyboard=keyboard_rows)

    try:
        notification_service = AdminNotificationService(callback.bot)
        await notification_service.send_admin_notification(
            admin_text, reply_markup=admin_keyboard, category=NotificationCategory.PARTNERS
        )
    except Exception as e:
        logger.error('Ошибка отправки уведомления админам о заявке на вывод', error=e)

    # Уведомление в топик, если настроено
    topic_id = settings.REFERRAL_WITHDRAWAL_NOTIFICATIONS_TOPIC_ID
    if topic_id and settings.ADMIN_NOTIFICATIONS_CHAT_ID:
        try:
            await callback.bot.send_message(
                chat_id=settings.ADMIN_NOTIFICATIONS_CHAT_ID,
                message_thread_id=topic_id,
                text=admin_text,
                reply_markup=admin_keyboard,
                parse_mode='HTML',
            )
        except Exception as e:
            logger.error('Ошибка отправки уведомления в топик о заявке на вывод', error=e)

    # Отвечаем пользователю
    text = texts.t(
        'REFERRAL_WITHDRAWAL_SUCCESS',
        '✅ <b>Заявка №{id} на {amount} отправлена</b>\nМы проверим её и сообщим о решении.',
    ).format(id=request.id, amount=texts.format_price(amount_kopeks))

    keyboard = types.InlineKeyboardMarkup(
        inline_keyboard=[[types.InlineKeyboardButton(text=texts.BACK, callback_data='menu_referrals')]]
    )

    await edit_or_answer_photo(callback, text, keyboard)
    await callback.answer()


async def cancel_withdrawal_request(callback: types.CallbackQuery, db_user: User, state: FSMContext):
    """Отменяет процесс создания заявки на вывод."""
    await state.clear()
    texts = get_texts(db_user.language)
    await callback.answer(texts.t('CANCELLED', 'Отменено'))

    # Возвращаем в меню партнёрки
    keyboard = types.InlineKeyboardMarkup(
        inline_keyboard=[[types.InlineKeyboardButton(text=texts.BACK, callback_data='menu_referrals')]]
    )
    await edit_or_answer_photo(callback, texts.t('REFERRAL_WITHDRAWAL_CANCELLED', '❌ Заявка отменена'), keyboard)


def register_handlers(dp: Dispatcher):
    dp.callback_query.register(show_referral_info, F.data == 'menu_referrals')
    dp.inline_query.register(answer_invite_inline_query)

    dp.callback_query.register(create_invite_message, F.data == 'referral_create_invite')

    dp.callback_query.register(show_referral_qr, F.data == 'referral_show_qr')

    dp.callback_query.register(show_detailed_referral_list, F.data == 'referral_list')

    dp.callback_query.register(show_referral_analytics, F.data == 'referral_analytics')

    async def handle_referral_list_page(callback: types.CallbackQuery, db_user: User, db: AsyncSession):
        page = int(callback.data.split('_')[-1])
        await show_detailed_referral_list(callback, db_user, db, page)

    dp.callback_query.register(handle_referral_list_page, F.data.startswith('referral_list_page_'))

    # Хендлеры вывода реферального баланса
    dp.callback_query.register(show_withdrawal_info, F.data == 'referral_withdrawal')

    dp.callback_query.register(start_withdrawal_request, F.data == 'referral_withdrawal_start')

    dp.callback_query.register(process_withdrawal_amount_callback, F.data.startswith('referral_withdrawal_amount_'))

    dp.callback_query.register(confirm_withdrawal_request, F.data == 'referral_withdrawal_confirm')

    dp.callback_query.register(cancel_withdrawal_request, F.data == 'referral_withdrawal_cancel')

    # Обработка текстового ввода суммы
    dp.message.register(process_withdrawal_amount, ReferralWithdrawalStates.waiting_for_amount)

    # Обработка текстового ввода реквизитов
    dp.message.register(process_payment_details, ReferralWithdrawalStates.waiting_for_payment_details)
