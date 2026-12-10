import html
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import structlog
from aiogram import Dispatcher, F, types
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database.crud.promo_group import (
    get_auto_assign_promo_groups,
    has_auto_assign_promo_groups,
)
from app.database.crud.transaction import get_user_total_spent_kopeks
from app.database.crud.user import update_user
from app.database.crud.user_message import get_random_active_message
from app.database.models import PromoGroup, User
from app.handlers.subscription.traffic import add_traffic, handle_add_traffic
from app.keyboards.inline import (
    get_info_menu_keyboard,
    get_language_selection_keyboard,
    get_main_menu_keyboard,
)
from app.keyboards.main_menu import is_trial_available
from app.localization.texts import get_rules, get_texts
from app.services.faq_service import FaqService
from app.services.main_menu_button_service import MainMenuButtonService
from app.services.privacy_policy_service import PrivacyPolicyService
from app.services.public_offer_service import PublicOfferService
from app.services.support_settings_service import SupportSettingsService
from app.utils.formatters import (
    format_days_declension,
    format_devices_count,
    format_human_date,
    format_time_left,
    format_valid_for,
)
from app.utils.photo_message import edit_or_answer_photo
from app.utils.pricing_utils import format_period_description
from app.utils.promo_offer import (
    build_promo_offer_hint,
    build_test_access_hint,
)
from app.utils.timezone import format_local_datetime


logger = structlog.get_logger(__name__)


def _format_rubles(amount_kopeks: int) -> str:
    rubles = Decimal(amount_kopeks) / Decimal(100)

    if rubles == rubles.to_integral_value():
        formatted = f'{rubles:,.0f}'
    else:
        formatted = f'{rubles:,.2f}'

    return f'{formatted.replace(",", " ")} ₽'


def _collect_period_discounts(group: PromoGroup) -> dict[int, int]:
    discounts: dict[int, int] = {}
    raw_discounts = getattr(group, 'period_discounts', None)

    if isinstance(raw_discounts, dict):
        for key, value in raw_discounts.items():
            try:
                period = int(key)
                percent = int(value)
            except (TypeError, ValueError):
                continue

            normalized_percent = max(0, min(100, percent))
            if normalized_percent > 0:
                discounts[period] = normalized_percent

    if group.is_default and settings.is_base_promo_group_period_discount_enabled():
        try:
            base_discounts = settings.get_base_promo_group_period_discounts() or {}
        except Exception:
            base_discounts = {}

        for key, value in base_discounts.items():
            try:
                period = int(key)
                percent = int(value)
            except (TypeError, ValueError):
                continue

            if period in discounts:
                continue

            normalized_percent = max(0, min(100, percent))
            if normalized_percent > 0:
                discounts[period] = normalized_percent

    return dict(sorted(discounts.items()))


def _build_group_discount_lines(group: PromoGroup, texts, language: str) -> list[str]:
    lines: list[str] = []

    if getattr(group, 'server_discount_percent', 0) > 0:
        lines.append(
            texts.t('PROMO_GROUP_DISCOUNT_SERVERS', '🌍 Серверы: {percent}%').format(
                percent=group.server_discount_percent
            )
        )

    if getattr(group, 'traffic_discount_percent', 0) > 0:
        lines.append(
            texts.t('PROMO_GROUP_DISCOUNT_TRAFFIC', '📊 Трафик: {percent}%').format(
                percent=group.traffic_discount_percent
            )
        )

    if getattr(group, 'device_discount_percent', 0) > 0:
        lines.append(
            texts.t('PROMO_GROUP_DISCOUNT_DEVICES', '📱 Доп. устройства: {percent}%').format(
                percent=group.device_discount_percent
            )
        )

    period_discounts = _collect_period_discounts(group)

    if period_discounts:
        lines.append(
            texts.t(
                'PROMO_GROUP_PERIOD_DISCOUNTS_HEADER',
                '⏳ Скидки за длительный период:',
            )
        )

        for period_days, percent in period_discounts.items():
            lines.append(
                texts.t(
                    'PROMO_GROUP_PERIOD_DISCOUNT_ITEM',
                    '{period} — {percent}%',
                ).format(
                    period=format_period_description(period_days, language),
                    percent=percent,
                )
            )

    return lines


async def build_main_menu(db: AsyncSession, db_user: User) -> tuple[str, types.InlineKeyboardMarkup]:
    """Text and keyboard of the main menu: the one place every entry point uses.

    /start, "Назад", language change and post-registration all render the
    menu through here, so it looks the same whichever way the user got to it.
    """
    texts = get_texts(db_user.language)
    subscription = db_user.subscription

    menu_text = await get_main_menu_text(db_user, texts, db)

    is_admin = settings.is_admin(db_user.telegram_id)
    is_moderator = (not is_admin) and SupportSettingsService.is_moderator(db_user.telegram_id)

    custom_buttons = []
    if not settings.is_text_main_menu_mode():
        has_active_subscription = any(sub.is_active for sub in (getattr(db_user, 'subscriptions', None) or []))
        custom_buttons = await MainMenuButtonService.get_buttons_for_user(
            db,
            is_admin=is_admin,
            has_active_subscription=has_active_subscription,
            subscription_is_active=has_active_subscription,
        )

    keyboard = get_main_menu_keyboard(
        language=db_user.language,
        is_admin=is_admin,
        is_moderator=is_moderator,
        has_had_paid_subscription=db_user.has_had_paid_subscription,
        balance_kopeks=db_user.balance_kopeks,
        subscription=subscription,
        custom_buttons=custom_buttons,
        auth_type=getattr(db_user, 'auth_type', None),
    )
    return menu_text, keyboard


async def _trial_days_if_available(db: AsyncSession, user: User) -> int | None:
    """The real trial length for a person who can still take the trial, else None."""
    if not is_trial_available(
        getattr(user, 'subscription', None),
        has_had_paid_subscription=user.has_had_paid_subscription,
        auth_type=getattr(user, 'auth_type', None),
    ):
        return None
    try:
        from app.services.trial_activation_service import get_trial_params

        return (await get_trial_params(db)).days
    except Exception as error:
        logger.debug('Не удалось узнать длину бесплатной подписки', error=error)
        return None


async def _monthly_price_from(db: AsyncSession, user: User) -> str:
    """«99 ₽»: the cheapest month among the tariffs this person can buy, or '' when it cannot be told."""
    if not settings.is_tariffs_mode():
        return ''
    try:
        from app.database.crud.tariff import get_tariffs_for_user
        from app.handlers.subscription.tariff_purchase import tariff_list_price

        prices = []
        for tariff in await get_tariffs_for_user(db, getattr(user, 'promo_group_id', None)):
            if getattr(tariff, 'is_daily', False):
                continue
            list_price = tariff_list_price(tariff, user)
            if list_price and list_price[1] == 30:
                prices.append(list_price[0])
    except Exception as error:
        logger.debug('Не удалось узнать минимальную цену тарифа', error=error)
        return ''
    return settings.format_price(min(prices)) if prices else ''


async def show_main_menu(
    callback: types.CallbackQuery,
    db_user: User,
    db: AsyncSession,
    *,
    skip_callback_answer: bool = False,
):
    if db_user is None:
        # Пользователь не найден, используем язык по умолчанию
        texts = get_texts(settings.DEFAULT_LANGUAGE)
        await callback.answer(
            texts.t(
                'USER_NOT_FOUND_ERROR',
                'Ошибка: пользователь не найден.',
            ),
            show_alert=True,
        )
        return

    db_user.last_activity = datetime.now(UTC)
    await db.commit()

    menu_text, keyboard = await build_main_menu(db, db_user)

    await edit_or_answer_photo(
        callback=callback,
        caption=menu_text,
        keyboard=keyboard,
        parse_mode='HTML',
    )
    if not skip_callback_answer:
        await callback.answer()


async def handle_profile_unavailable(callback: types.CallbackQuery) -> None:
    language = getattr(callback.from_user, 'language_code', None) or settings.DEFAULT_LANGUAGE
    try:
        texts = get_texts(language)
    except Exception:
        texts = get_texts()

    await callback.answer(
        texts.t(
            'MENU_PROFILE_UNAVAILABLE',
            '❗️ Личный кабинет пока недоступен. Попробуйте позже.',
        ),
        show_alert=True,
    )


async def show_service_rules(callback: types.CallbackQuery, db_user: User, db: AsyncSession):
    if db_user is None:
        # Пользователь не найден, используем язык по умолчанию
        texts = get_texts(settings.DEFAULT_LANGUAGE)
        await callback.answer(
            texts.t(
                'USER_NOT_FOUND_ERROR',
                'Ошибка: пользователь не найден.',
            ),
            show_alert=True,
        )
        return

    from app.database.crud.rules import get_current_rules_content

    texts = get_texts(db_user.language)
    rules_text = await get_current_rules_content(db, db_user.language)

    if not rules_text:
        rules_text = await get_rules(db_user.language)

    await callback.message.edit_text(
        f'{texts.t("RULES_HEADER", "📋 <b>Правила сервиса</b>")}\n\n{rules_text}',
        reply_markup=types.InlineKeyboardMarkup(
            inline_keyboard=[[types.InlineKeyboardButton(text=texts.BACK, callback_data='back_to_menu')]]
        ),
    )
    await callback.answer()


async def show_info_menu(
    callback: types.CallbackQuery,
    db_user: User,
    db: AsyncSession,
):
    if db_user is None:
        # Пользователь не найден, используем язык по умолчанию
        texts = get_texts(settings.DEFAULT_LANGUAGE)
        await callback.answer(
            texts.t(
                'USER_NOT_FOUND_ERROR',
                'Ошибка: пользователь не найден.',
            ),
            show_alert=True,
        )
        return

    texts = get_texts(db_user.language)

    caption = texts.t('MENU_INFO_HEADER', 'ℹ️ <b>Инфо</b>')

    privacy_enabled = await PrivacyPolicyService.is_policy_enabled(db, db_user.language)
    public_offer_enabled = await PublicOfferService.is_offer_enabled(db, db_user.language)
    faq_enabled = await FaqService.is_enabled(db, db_user.language)
    promo_groups_available = await has_auto_assign_promo_groups(db)

    await edit_or_answer_photo(
        callback=callback,
        caption=caption,
        keyboard=get_info_menu_keyboard(
            language=db_user.language,
            show_privacy_policy=privacy_enabled,
            show_public_offer=public_offer_enabled,
            show_faq=faq_enabled,
            show_promo_groups=promo_groups_available,
        ),
        parse_mode='HTML',
    )
    await callback.answer()


async def show_promo_groups_info(
    callback: types.CallbackQuery,
    db_user: User,
    db: AsyncSession,
):
    if db_user is None:
        # Пользователь не найден, используем язык по умолчанию
        texts = get_texts(settings.DEFAULT_LANGUAGE)
        await callback.answer(
            texts.t(
                'USER_NOT_FOUND_ERROR',
                'Ошибка: пользователь не найден.',
            ),
            show_alert=True,
        )
        return

    texts = get_texts(db_user.language)

    promo_groups = await get_auto_assign_promo_groups(db)

    keyboard = types.InlineKeyboardMarkup(
        inline_keyboard=[[types.InlineKeyboardButton(text=texts.BACK, callback_data='menu_info')]]
    )

    if not promo_groups:
        empty_text = texts.t(
            'PROMO_GROUPS_INFO_EMPTY',
            'Промогруппы с автовыдачей ещё не настроены.',
        )
        header = texts.t('PROMO_GROUPS_INFO_HEADER', '🎯 <b>Промогруппы</b>')
        message = f'{header}\n\n{empty_text}' if empty_text else header

        await callback.message.edit_text(
            message,
            reply_markup=keyboard,
            parse_mode='HTML',
        )
        await callback.answer()
        return

    total_spent_kopeks = await get_user_total_spent_kopeks(db, db_user.id)
    total_spent_text = _format_rubles(total_spent_kopeks)

    sorted_groups = sorted(
        promo_groups,
        key=lambda group: (group.auto_assign_total_spent_kopeks or 0, group.id),
    )

    achieved_groups: list[PromoGroup] = [
        group
        for group in sorted_groups
        if (group.auto_assign_total_spent_kopeks or 0) > 0
        and total_spent_kopeks >= (group.auto_assign_total_spent_kopeks or 0)
    ]

    current_group = next(
        (group for group in sorted_groups if group.id == db_user.promo_group_id),
        None,
    )

    if not current_group and achieved_groups:
        current_group = achieved_groups[-1]

    next_group = next(
        (group for group in sorted_groups if (group.auto_assign_total_spent_kopeks or 0) > total_spent_kopeks),
        None,
    )

    header = texts.t('PROMO_GROUPS_INFO_HEADER', '🎯 <b>Промогруппы</b>')
    lines: list[str] = [header, '']

    spent_line = texts.t(
        'PROMO_GROUPS_INFO_TOTAL_SPENT',
        '💰 Потрачено в боте: {amount}',
    ).format(amount=total_spent_text)
    lines.append(spent_line)

    if current_group:
        lines.append(
            texts.t(
                'PROMO_GROUPS_INFO_CURRENT_LEVEL',
                '🏆 Текущий уровень: {name}',
            ).format(name=html.escape(current_group.name)),
        )
    else:
        lines.append(
            texts.t(
                'PROMO_GROUPS_INFO_NO_LEVEL',
                '🏆 Текущий уровень: пока не получен',
            )
        )

    if next_group:
        remaining_kopeks = (next_group.auto_assign_total_spent_kopeks or 0) - total_spent_kopeks
        lines.append(
            texts.t(
                'PROMO_GROUPS_INFO_NEXT_LEVEL',
                '📈 До уровня «{name}»: осталось {amount}',
            ).format(
                name=html.escape(next_group.name),
                amount=_format_rubles(max(remaining_kopeks, 0)),
            )
        )
    else:
        lines.append(
            texts.t(
                'PROMO_GROUPS_INFO_MAX_LEVEL',
                '🏆 Вы уже получили максимальный уровень скидок!',
            )
        )

    lines.extend(['', texts.t('PROMO_GROUPS_INFO_LEVELS_HEADER', '📋 Уровни с автовыдачей:')])

    for group in sorted_groups:
        threshold = group.auto_assign_total_spent_kopeks or 0
        status_icon = '✅' if total_spent_kopeks >= threshold else '🔒'
        lines.append(
            texts.t(
                'PROMO_GROUPS_INFO_LEVEL_LINE',
                '{status} <b>{name}</b> — от {amount}',
            ).format(
                status=status_icon,
                name=html.escape(group.name),
                amount=_format_rubles(threshold),
            )
        )

        discount_lines = _build_group_discount_lines(group, texts, db_user.language)
        for discount_line in discount_lines:
            if discount_line:
                lines.append(f'   {discount_line}')

        lines.append('')

    while lines and not lines[-1]:
        lines.pop()

    message_text = '\n'.join(lines)

    await callback.message.edit_text(
        message_text,
        reply_markup=keyboard,
        parse_mode='HTML',
    )
    await callback.answer()


async def show_faq_pages(
    callback: types.CallbackQuery,
    db_user: User,
    db: AsyncSession,
):
    if db_user is None:
        # Пользователь не найден, используем язык по умолчанию
        texts = get_texts(settings.DEFAULT_LANGUAGE)
        await callback.answer(
            texts.t(
                'USER_NOT_FOUND_ERROR',
                'Ошибка: пользователь не найден.',
            ),
            show_alert=True,
        )
        return

    texts = get_texts(db_user.language)

    pages = await FaqService.get_pages(db, db_user.language)
    if not pages:
        await callback.answer(
            texts.t('FAQ_NOT_AVAILABLE', 'FAQ временно недоступен.'),
            show_alert=True,
        )
        return

    header = texts.t('FAQ_HEADER', '❓ <b>FAQ</b>')
    prompt = texts.t('FAQ_PAGES_PROMPT', 'Выберите вопрос:')
    caption = f'{header}\n\n{prompt}' if prompt else header

    buttons: list[list[types.InlineKeyboardButton]] = []
    for index, page in enumerate(pages, start=1):
        raw_title = (page.title or '').strip()
        if not raw_title:
            raw_title = texts.t('FAQ_PAGE_UNTITLED', 'Без названия')
        if len(raw_title) > 60:
            raw_title = f'{raw_title[:57]}...'
        buttons.append(
            [
                types.InlineKeyboardButton(
                    text=f'{index}. {raw_title}',
                    callback_data=f'menu_faq_page:{page.id}:1',
                )
            ]
        )

    buttons.append([types.InlineKeyboardButton(text=texts.BACK, callback_data='menu_info')])

    await callback.message.edit_text(
        caption,
        reply_markup=types.InlineKeyboardMarkup(inline_keyboard=buttons),
        disable_web_page_preview=settings.DISABLE_WEB_PAGE_PREVIEW,
    )
    await callback.answer()


async def show_faq_page(
    callback: types.CallbackQuery,
    db_user: User,
    db: AsyncSession,
):
    if db_user is None:
        # Пользователь не найден, используем язык по умолчанию
        texts = get_texts(settings.DEFAULT_LANGUAGE)
        await callback.answer(
            texts.t(
                'USER_NOT_FOUND_ERROR',
                'Ошибка: пользователь не найден.',
            ),
            show_alert=True,
        )
        return

    texts = get_texts(db_user.language)

    raw_data = callback.data or ''
    parts = raw_data.split(':')

    page_id = None
    requested_page = 1

    if len(parts) >= 2:
        try:
            page_id = int(parts[1])
        except ValueError:
            page_id = None

    if len(parts) >= 3:
        try:
            requested_page = int(parts[2])
        except ValueError:
            requested_page = 1

    if not page_id:
        await callback.answer()
        return

    page = await FaqService.get_page(db, page_id, db_user.language)

    if not page or not page.is_active:
        await callback.answer(
            texts.t('FAQ_PAGE_NOT_AVAILABLE', 'Эта страница FAQ недоступна.'),
            show_alert=True,
        )
        return

    content_pages = FaqService.split_content_into_pages(page.content)

    if not content_pages:
        await callback.answer(
            texts.t('FAQ_PAGE_EMPTY', 'Текст для этой страницы ещё не добавлен.'),
            show_alert=True,
        )
        return

    total_pages = len(content_pages)
    current_page = max(1, min(requested_page, total_pages))

    header = texts.t('FAQ_HEADER', '❓ <b>FAQ</b>')
    title_template = texts.t('FAQ_PAGE_TITLE', '<b>{title}</b>')
    page_title = (page.title or '').strip()
    if not page_title:
        page_title = texts.t('FAQ_PAGE_UNTITLED', 'Без названия')
    title_block = title_template.format(title=html.escape(page_title))

    body = content_pages[current_page - 1]

    footer_template = texts.t(
        'FAQ_PAGE_FOOTER',
        'Страница {current} из {total}',
    )
    footer = ''
    if total_pages > 1 and footer_template:
        try:
            footer = footer_template.format(current=current_page, total=total_pages)
        except Exception:
            footer = f'{current_page}/{total_pages}'

    parts_to_join = [header, title_block]
    if body:
        parts_to_join.append(body)
    if footer:
        parts_to_join.append(f'<code>{footer}</code>')

    message_text = '\n\n'.join(segment for segment in parts_to_join if segment)

    keyboard_rows: list[list[types.InlineKeyboardButton]] = []

    if total_pages > 1:
        nav_row: list[types.InlineKeyboardButton] = []
        if current_page > 1:
            nav_row.append(
                types.InlineKeyboardButton(
                    text=texts.t('PAGINATION_PREV', '⬅️'),
                    callback_data=f'menu_faq_page:{page.id}:{current_page - 1}',
                )
            )

        nav_row.append(
            types.InlineKeyboardButton(
                text=f'{current_page}/{total_pages}',
                callback_data='noop',
            )
        )

        if current_page < total_pages:
            nav_row.append(
                types.InlineKeyboardButton(
                    text=texts.t('PAGINATION_NEXT', '➡️'),
                    callback_data=f'menu_faq_page:{page.id}:{current_page + 1}',
                )
            )

        keyboard_rows.append(nav_row)

    keyboard_rows.append(
        [
            types.InlineKeyboardButton(
                text=texts.t('FAQ_BACK_TO_LIST', '⬅️ К списку FAQ'),
                callback_data='menu_faq',
            )
        ]
    )
    keyboard_rows.append([types.InlineKeyboardButton(text=texts.BACK, callback_data='menu_info')])

    await callback.message.edit_text(
        message_text,
        reply_markup=types.InlineKeyboardMarkup(inline_keyboard=keyboard_rows),
        disable_web_page_preview=settings.DISABLE_WEB_PAGE_PREVIEW,
    )
    await callback.answer()


async def show_privacy_policy(
    callback: types.CallbackQuery,
    db_user: User,
    db: AsyncSession,
):
    if db_user is None:
        # Пользователь не найден, используем язык по умолчанию
        texts = get_texts(settings.DEFAULT_LANGUAGE)
        await callback.answer(
            texts.t(
                'USER_NOT_FOUND_ERROR',
                'Ошибка: пользователь не найден.',
            ),
            show_alert=True,
        )
        return

    texts = get_texts(db_user.language)

    raw_page = 1
    if callback.data and ':' in callback.data:
        try:
            raw_page = int(callback.data.split(':', 1)[1])
        except ValueError:
            raw_page = 1

    raw_page = max(raw_page, 1)

    policy = await PrivacyPolicyService.get_active_policy(db, db_user.language)

    if not policy:
        await callback.answer(
            texts.t(
                'PRIVACY_POLICY_NOT_AVAILABLE',
                'Политика конфиденциальности временно недоступна.',
            ),
            show_alert=True,
        )
        return

    pages = PrivacyPolicyService.split_content_into_pages(policy.content)

    if not pages:
        await callback.answer(
            texts.t(
                'PRIVACY_POLICY_EMPTY_ALERT',
                'Политика конфиденциальности ещё не заполнена.',
            ),
            show_alert=True,
        )
        return

    total_pages = len(pages)
    current_page = min(raw_page, total_pages)

    header = texts.t(
        'PRIVACY_POLICY_HEADER',
        '🛡️ <b>Политика конфиденциальности</b>',
    )
    body = pages[current_page - 1]

    footer_template = texts.t(
        'PRIVACY_POLICY_PAGE_INFO',
        'Страница {current} из {total}',
    )
    footer = ''
    if total_pages > 1 and footer_template:
        try:
            footer = footer_template.format(current=current_page, total=total_pages)
        except Exception:
            footer = f'{current_page}/{total_pages}'

    message_text = header
    if body:
        message_text += f'\n\n{body}'
    if footer:
        message_text += f'\n\n<code>{footer}</code>'

    keyboard_rows: list[list[types.InlineKeyboardButton]] = []

    if total_pages > 1:
        nav_row: list[types.InlineKeyboardButton] = []
        if current_page > 1:
            nav_row.append(
                types.InlineKeyboardButton(
                    text=texts.t('PAGINATION_PREV', '⬅️'),
                    callback_data=f'menu_privacy_policy:{current_page - 1}',
                )
            )

        nav_row.append(
            types.InlineKeyboardButton(
                text=f'{current_page}/{total_pages}',
                callback_data='noop',
            )
        )

        if current_page < total_pages:
            nav_row.append(
                types.InlineKeyboardButton(
                    text=texts.t('PAGINATION_NEXT', '➡️'),
                    callback_data=f'menu_privacy_policy:{current_page + 1}',
                )
            )

        keyboard_rows.append(nav_row)

    keyboard_rows.append([types.InlineKeyboardButton(text=texts.BACK, callback_data='menu_info')])

    await callback.message.edit_text(
        message_text,
        reply_markup=types.InlineKeyboardMarkup(inline_keyboard=keyboard_rows),
        disable_web_page_preview=settings.DISABLE_WEB_PAGE_PREVIEW,
    )
    await callback.answer()


async def show_public_offer(
    callback: types.CallbackQuery,
    db_user: User,
    db: AsyncSession,
):
    if db_user is None:
        # Пользователь не найден, используем язык по умолчанию
        texts = get_texts(settings.DEFAULT_LANGUAGE)
        await callback.answer(
            texts.t(
                'USER_NOT_FOUND_ERROR',
                'Ошибка: пользователь не найден.',
            ),
            show_alert=True,
        )
        return

    texts = get_texts(db_user.language)

    raw_page = 1
    if callback.data and ':' in callback.data:
        try:
            raw_page = int(callback.data.split(':', 1)[1])
        except ValueError:
            raw_page = 1

    raw_page = max(raw_page, 1)

    offer = await PublicOfferService.get_active_offer(db, db_user.language)

    if not offer:
        await callback.answer(
            texts.t(
                'PUBLIC_OFFER_NOT_AVAILABLE',
                'Публичная оферта временно недоступна.',
            ),
            show_alert=True,
        )
        return

    pages = PublicOfferService.split_content_into_pages(offer.content)

    if not pages:
        await callback.answer(
            texts.t(
                'PUBLIC_OFFER_EMPTY_ALERT',
                'Публичная оферта ещё не заполнена.',
            ),
            show_alert=True,
        )
        return

    total_pages = len(pages)
    current_page = min(raw_page, total_pages)

    header = texts.t(
        'PUBLIC_OFFER_HEADER',
        '📄 <b>Публичная оферта</b>',
    )
    body = pages[current_page - 1]

    footer_template = texts.t(
        'PUBLIC_OFFER_PAGE_INFO',
        'Страница {current} из {total}',
    )
    footer = ''
    if total_pages > 1 and footer_template:
        try:
            footer = footer_template.format(current=current_page, total=total_pages)
        except Exception:
            footer = f'{current_page}/{total_pages}'

    message_text = header
    if body:
        message_text += f'\n\n{body}'
    if footer:
        message_text += f'\n\n<code>{footer}</code>'

    keyboard_rows: list[list[types.InlineKeyboardButton]] = []

    if total_pages > 1:
        nav_row: list[types.InlineKeyboardButton] = []
        if current_page > 1:
            nav_row.append(
                types.InlineKeyboardButton(
                    text=texts.t('PAGINATION_PREV', '⬅️'),
                    callback_data=f'menu_public_offer:{current_page - 1}',
                )
            )

        nav_row.append(
            types.InlineKeyboardButton(
                text=f'{current_page}/{total_pages}',
                callback_data='noop',
            )
        )

        if current_page < total_pages:
            nav_row.append(
                types.InlineKeyboardButton(
                    text=texts.t('PAGINATION_NEXT', '➡️'),
                    callback_data=f'menu_public_offer:{current_page + 1}',
                )
            )

        keyboard_rows.append(nav_row)

    keyboard_rows.append([types.InlineKeyboardButton(text=texts.BACK, callback_data='menu_info')])

    await callback.message.edit_text(
        message_text,
        reply_markup=types.InlineKeyboardMarkup(inline_keyboard=keyboard_rows),
        disable_web_page_preview=settings.DISABLE_WEB_PAGE_PREVIEW,
    )
    await callback.answer()


async def show_language_menu(
    callback: types.CallbackQuery,
    db_user: User,
    db: AsyncSession,
):
    if db_user is None:
        # Пользователь не найден, используем язык по умолчанию
        texts = get_texts(settings.DEFAULT_LANGUAGE)
        await callback.answer(
            texts.t(
                'USER_NOT_FOUND_ERROR',
                'Ошибка: пользователь не найден.',
            ),
            show_alert=True,
        )
        return

    texts = get_texts(db_user.language)

    await edit_or_answer_photo(
        callback=callback,
        caption=texts.t('LANGUAGE_PROMPT', '🔤 Выберите язык интерфейса:'),
        keyboard=get_language_selection_keyboard(
            current_language=db_user.language,
            include_back=True,
            language=db_user.language,
            back_callback='menu_info',
        ),
        parse_mode='HTML',
    )
    await callback.answer()


async def process_language_change(
    callback: types.CallbackQuery,
    db_user: User,
    db: AsyncSession,
):
    if db_user is None:
        # Пользователь не найден, используем язык по умолчанию
        texts = get_texts(settings.DEFAULT_LANGUAGE)
        await callback.answer(
            texts.t(
                'USER_NOT_FOUND_ERROR',
                'Ошибка: пользователь не найден.',
            ),
            show_alert=True,
        )
        return

    texts = get_texts(db_user.language)

    selected_raw = (callback.data or '').split(':', 1)[-1]
    normalized_selected = selected_raw.strip().lower()

    available_map = {
        lang.strip().lower(): lang.strip()
        for lang in settings.get_available_languages()
        if isinstance(lang, str) and lang.strip()
    }

    if normalized_selected not in available_map:
        await callback.answer('❌ Unsupported language', show_alert=True)
        return

    resolved_language = available_map[normalized_selected].lower()

    if db_user.language.lower() == normalized_selected:
        await show_main_menu(
            callback,
            db_user,
            db,
            skip_callback_answer=True,
        )
        await callback.answer(texts.t('LANGUAGE_SELECTED', '🔤 Язык интерфейса обновлен.'))
        return

    updated_user = await update_user(db, db_user, language=resolved_language)
    texts = get_texts(updated_user.language)

    await show_main_menu(
        callback,
        updated_user,
        db,
        skip_callback_answer=True,
    )
    await callback.answer(texts.t('LANGUAGE_SELECTED', '🔤 Язык интерфейса обновлен.'))


async def handle_back_to_menu(callback: types.CallbackQuery, state: FSMContext, db_user: User, db: AsyncSession):
    if db_user is None:
        # Пользователь не найден, используем язык по умолчанию
        texts = get_texts(settings.DEFAULT_LANGUAGE)
        await callback.answer(
            texts.t(
                'USER_NOT_FOUND_ERROR',
                'Ошибка: пользователь не найден.',
            ),
            show_alert=True,
        )
        return

    await state.clear()

    menu_text, keyboard = await build_main_menu(db, db_user)

    await edit_or_answer_photo(
        callback=callback,
        caption=menu_text,
        keyboard=keyboard,
        parse_mode='HTML',
    )
    await callback.answer()


def _status_card(headline: str, *lines: str) -> str:
    """The main menu's status: the state in bold, then one fact per line."""
    return '\n'.join([headline, *(line for line in lines if line)])


def _gigabytes(value: float, language: str) -> str:
    """«12,4», «50»: one decimal at most, with a comma where the language writes one."""
    text = f'{value:.1f}'.rstrip('0').rstrip('.')
    return text.replace('.', ',') if language.split('-')[0] in {'ru', 'ua', 'uk'} else text


def _menu_facts(texts, subscription, tariff) -> tuple[str, str]:
    """«⚡ Тариф «Безлимит» · 5 устройств» and, when traffic is limited, «📈 Обход белых списков: 12,4 из 50 ГБ»."""
    from app.handlers.subscription.tariff_purchase import _tariff_icon_and_name

    language = texts.language
    devices = format_devices_count(subscription.device_limit, language) if subscription.device_limit else ''
    if tariff:
        icon, name = _tariff_icon_and_name(tariff)
        plan = texts.t('MAIN_MENU_TARIFF', '{icon} Тариф «{name}»').format(
            icon=html.escape(icon or '📦'), name=html.escape(name)
        )
        plan_line = f'{plan} · {devices}' if devices else plan
    else:
        plan_line = f'📱 {devices}' if devices else ''

    limit = subscription.traffic_limit_gb or 0
    if not limit:
        return plan_line, ''
    # On tariffs the gigabytes count only on the servers that bypass whitelists.
    if tariff:
        traffic = texts.t('MAIN_MENU_TRAFFIC_BYPASS', '📈 Обход белых списков: {used} из {limit} ГБ')
    else:
        traffic = texts.t('MAIN_MENU_TRAFFIC', '📈 Трафик: {used} из {limit} ГБ')
    used = _gigabytes(subscription.traffic_used_gb or 0, language)
    return plan_line, traffic.format(used=used, limit=limit)


def _get_subscription_status(
    user: User, texts, tariff=None, trial_days: int | None = None, price_from: str = ''
) -> str:
    """The status card.

    *trial_days* is the real trial length (the trial tariff may override the
    setting); *price_from* is the cheapest month, «99 ₽», for a new person.
    """
    subscription = getattr(user, 'subscription', None)
    no_subscription = texts.t('SUB_STATUS_NONE', '💎 <b>Подписки пока нет</b>')
    new_user_lines: list[str] = []
    if is_trial_available(
        subscription,
        has_had_paid_subscription=user.has_had_paid_subscription,
        auth_type=getattr(user, 'auth_type', None),
    ):
        # A new person: the free days and that no card is asked first, what
        # Ulya gives second, and what it costs after the trial last.
        no_subscription = texts.t('MAIN_MENU_TRIAL_HINT', '🎁 <b>Сначала проверьте VPN, потом платите</b>').format(
            days=format_days_declension(trial_days or settings.TRIAL_DURATION_DAYS, texts.language)
        )
        new_user_lines.append(texts.t('SUB_STATUS_NEW_USER', 'VPN работает даже при белых списках.'))
        if price_from:
            new_user_lines.append(
                texts.t('MAIN_MENU_PRICE_FROM', 'Если понравится, подписка стоит от {price} в месяц.').format(
                    price=price_from
                )
            )
    if not subscription:
        return _status_card(no_subscription, *new_user_lines)

    # Reserve-squad grace: подписка локально уже истекла (её status/end_date не
    # подменяются — grace живёт только в панели, см. grant_reserve_squad_grace),
    # поэтому показываем не "Активна", а временный доступ. Дедлайн считаем от
    # момента выдачи: end_date здесь — это реальная прошедшая дата окончания.
    granted_at = getattr(subscription, 'reserve_access_granted_at', None)
    if granted_at:
        grace_expire_at = granted_at + timedelta(days=settings.RESERVE_GRACE_DAYS)
        return texts.t(
            'SUB_STATUS_RESERVE_GRACE',
            '⚠️ <b>Подписка закончилась</b>\nВременный доступ действует {left}',
        ).format(left=format_valid_for(grace_expire_at, texts.language) or '—')

    current_time = datetime.now(UTC)
    actual_status = (subscription.actual_status or '').lower()
    end_date = getattr(subscription, 'end_date', None)
    end_date_text = format_human_date(end_date, texts.language) if end_date else None
    days_left = 0

    if subscription.end_date > current_time:
        days_left = (subscription.end_date - current_time).days

    days_text = format_days_declension(days_left, texts.language)
    period = ''
    until = ''
    if end_date_text:
        period = texts.t('MAIN_MENU_PERIOD', '🗓 До {date}, осталось {days}').format(date=end_date_text, days=days_text)
        until = texts.t('MAIN_MENU_UNTIL', '🗓 До {date}').format(date=end_date_text)
    plan_line, traffic_line = _menu_facts(texts, subscription, tariff)

    if actual_status == 'pending':
        return _status_card(no_subscription, *new_user_lines)

    if actual_status == 'disabled':
        return _status_card(texts.t('SUB_STATUS_DISABLED', '🚫 <b>Подписка отключена</b>'), plan_line)

    if actual_status == 'limited':
        # The panel switches the whole VPN off when the mobile gigabytes run out;
        # renewing does not bring them back, a tariff with a bigger limit does.
        from app.services.subscription_service import limited_until_suffix

        headline = texts.t('SUB_STATUS_LIMITED', '⚠️ <b>VPN выключен{until}</b>').format(
            until=limited_until_suffix(texts, tariff, subscription)
        )
        if getattr(subscription, 'is_trial', False):
            reason = texts.t(
                'SUB_STATUS_LIMITED_TRIAL_REASON',
                'Кончились гигабайты для мобильного интернета.\n\nНа любом тарифе VPN сразу включится.',
            )
        else:
            reason = texts.t(
                'SUB_STATUS_LIMITED_REASON',
                'Кончились гигабайты для мобильного интернета.\n\nСмените тариф, и VPN сразу включится.',
            )
        # Word for word as the notification: the tariff is in «Моя подписка», and the counter
        # here comes from the bot's database, which the webhook does not refresh (19.6 of 20 under «off»).
        return _status_card(headline, reason)

    if actual_status == 'expired':
        if getattr(subscription, 'is_trial', False):
            headline = texts.t(
                'SUB_STATUS_TRIAL_EXPIRED',
                '🚫 <b>Бесплатная подписка закончилась {end_date}</b>',
            ).format(end_date=end_date_text or '—')
            return _status_card(headline)
        headline = texts.t(
            'SUB_STATUS_EXPIRED',
            '🚫 <b>Подписка закончилась {end_date}</b>',
        ).format(end_date=end_date_text or '—')
        return _status_card(headline, plan_line)

    is_trial_subscription = getattr(subscription, 'is_trial', False)

    is_trial_like_status = actual_status == 'trial' or (is_trial_subscription and actual_status in {'active', 'trial'})

    if is_trial_like_status:
        if days_left > 1 and end_date_text:
            headline = texts.t('SUB_STATUS_TRIAL_ACTIVE', '🎁 <b>Бесплатная подписка</b>')
            return _status_card(headline, period, plan_line, traffic_line)
        # Hours, not «завтра»/«сегодня»: the bot does not know the person's time zone.
        headline = texts.t('SUB_STATUS_TRIAL_ENDS_IN', '⚠️ <b>Бесплатная подписка закончится {when}</b>').format(
            when=format_time_left(subscription.end_date, texts.language)
        )
        return _status_card(headline, plan_line, traffic_line)

    if actual_status == 'active':
        # Для суточных тарифов не показываем предупреждение об истечении
        if tariff and getattr(tariff, 'is_daily', False):
            headline = texts.t('SUB_STATUS_DAILY_ACTIVE', '✅ <b>Подписка активна</b>')
            return _status_card(headline, plan_line, traffic_line)

        if days_left > 7 and end_date_text:
            headline = texts.t('SUB_STATUS_ACTIVE_LONG', '✅ <b>Подписка активна</b>')
            return _status_card(headline, period, plan_line, traffic_line)
        if days_left > 1:
            headline = texts.t(
                'SUB_STATUS_ACTIVE_FEW_DAYS',
                '⚠️ <b>Подписка закончится через {days}</b>',
            ).format(days=days_text)
            return _status_card(headline, until, plan_line, traffic_line)
        headline = texts.t('SUB_STATUS_ACTIVE_ENDS_IN', '⚠️ <b>Подписка закончится {when}</b>').format(
            when=format_time_left(subscription.end_date, texts.language)
        )
        return _status_card(headline, plan_line, traffic_line)

    return texts.t('SUB_STATUS_UNKNOWN', '❓ Неизвестно')


async def _get_multi_tariff_status(user, texts, db: AsyncSession) -> tuple[str, str]:
    """Build subscription status text and tariff block for multi-tariff mode.

    Returns (subscription_status, tariff_info_block).
    """
    from app.database.crud.subscription import get_all_subscriptions_by_user_id

    subscriptions = await get_all_subscriptions_by_user_id(db, user.id)

    if not subscriptions:
        return texts.t('SUB_STATUS_NONE', '💎 <b>Подписки пока нет</b>'), ''

    current_time = datetime.now(UTC)
    lines: list[str] = []
    for sub in subscriptions:
        tariff_name = html.escape(sub.tariff.name) if sub.tariff else 'Подписка'
        actual = sub.actual_status

        if actual in ('active', 'trial'):
            emoji = '🟢'
        elif actual == 'limited':
            emoji = '🟡'
        else:
            emoji = '🔴'

        if actual == 'expired':
            status_suffix = ' — истекла'
        elif actual == 'disabled':
            status_suffix = ' — отключена'
        elif actual == 'limited':
            status_suffix = ' — лимит трафика'
        elif sub.end_date and sub.end_date > current_time:
            days_left = (sub.end_date - current_time).days
            end_str = format_local_datetime(sub.end_date, '%d.%m.%Y')
            status_suffix = f' — до {end_str} ({days_left} дн.)'
        else:
            status_suffix = ''

        lines.append(f'{emoji} <b>{tariff_name}</b>{status_suffix}')

    return '\n'.join(lines), ''


async def get_main_menu_text(user, texts, db: AsyncSession):
    from app.config import settings

    # Multi-tariff: show summary of all subscriptions
    if settings.is_multi_tariff_enabled():
        subscriptions_status, _ = await _get_multi_tariff_status(user, texts, db)

        base_text = texts.MAIN_MENU.format(
            user_name=html.escape(user.full_name or ''),
            subscription_status=subscriptions_status,
        )
    else:
        # Single-tariff mode: legacy behavior
        tariff = None

        subscription = getattr(user, 'subscription', None)
        if settings.is_tariffs_mode() and subscription and subscription.tariff_id:
            try:
                from app.database.crud.tariff import get_tariff_by_id

                tariff = await get_tariff_by_id(db, subscription.tariff_id)
            except Exception as e:
                logger.debug('Не удалось загрузить тариф для главного меню', error=e)

        trial_days = await _trial_days_if_available(db, user)
        price_from = await _monthly_price_from(db, user) if trial_days else ''

        base_text = texts.MAIN_MENU.format(
            user_name=html.escape(user.full_name or ''),
            subscription_status=_get_subscription_status(
                user, texts, tariff, trial_days=trial_days, price_from=price_from
            ),
        )

    info_sections: list[str] = []

    try:
        promo_hint = await build_promo_offer_hint(db, user, texts)
        if promo_hint:
            info_sections.append(promo_hint.strip())
    except Exception as hint_error:
        logger.debug(
            'Не удалось построить подсказку промо-предложения для пользователя',
            getattr=getattr(user, 'id', None),
            hint_error=hint_error,
        )

    try:
        test_access_hint = await build_test_access_hint(db, user, texts)
        if test_access_hint:
            info_sections.append(test_access_hint.strip())
    except Exception as test_error:
        logger.debug(
            'Не удалось построить подсказку тестового доступа для пользователя',
            getattr=getattr(user, 'id', None),
            test_error=test_error,
        )

    if info_sections:
        extra_block = '\n\n'.join(section for section in info_sections if section)
        if extra_block:
            base_text = f'{base_text}\n\n{extra_block}'

    try:
        random_message = await get_random_active_message(db)
        if random_message:
            return f'{base_text}\n\n{random_message}'

    except Exception as e:
        logger.error('Ошибка получения случайного сообщения', error=e)

    return base_text


async def handle_activate_button(callback: types.CallbackQuery, db_user: User, db: AsyncSession):
    """
    Умная кнопка активации — система сама решает что делать:
    - Если подписка активна — ничего не делать
    - Если подписка истекла — продлить с теми же параметрами
    - Если подписки нет — создать новую с дефолтными параметрами
    Выбирает максимальный период, который можно оплатить из баланса.
    """
    texts = get_texts(db_user.language)

    from app.database.crud.server_squad import get_available_server_squads
    from app.database.crud.subscription import create_paid_subscription, get_subscription_by_user_id
    from app.database.crud.transaction import create_transaction
    from app.database.crud.user import subtract_user_balance
    from app.database.models import PaymentMethod, TransactionType
    from app.services.subscription_renewal_service import SubscriptionRenewalService
    from app.services.subscription_service import SubscriptionService

    if settings.is_multi_tariff_enabled():
        from app.database.crud.subscription import get_active_subscriptions_by_user_id

        active_subs = await get_active_subscriptions_by_user_id(db, db_user.id)
        # For menu display: prefer non-daily, most days remaining
        non_daily = [s for s in active_subs if not getattr(s, 'is_daily_tariff', False)]
        _eligible = non_daily or active_subs
        subscription = max(_eligible, key=lambda s: s.days_left) if _eligible else None
    else:
        subscription = await get_subscription_by_user_id(db, db_user.id)

    # Если подписка активна — ничего не делаем
    if subscription and subscription.status == 'ACTIVE' and subscription.end_date > datetime.now(UTC):
        await callback.answer(
            texts.t('SUBSCRIPTION_ALREADY_ACTIVE', '✅ Подписка уже активна'),
            show_alert=True,
        )
        return

    # Определяем параметры подписки
    if subscription:
        # Есть подписка (возможно истекшая) — берём её параметры
        device_limit = subscription.device_limit or settings.DEFAULT_DEVICE_LIMIT
        traffic_limit_gb = subscription.traffic_limit_gb or 0
        connected_squads = subscription.connected_squads or []
    else:
        # Нет подписки — дефолтные параметры
        device_limit = settings.DEFAULT_DEVICE_LIMIT
        traffic_limit_gb = 0
        connected_squads = []

    # Если серверы не выбраны — берём бесплатные по умолчанию
    if not connected_squads:
        available_servers = await get_available_server_squads(db, promo_group_id=db_user.promo_group_id)
        connected_squads = [s.squad_uuid for s in available_servers if s.is_available and s.price_kopeks == 0]
        # Если бесплатных нет — берём первый доступный
        if not connected_squads and available_servers:
            connected_squads = [available_servers[0].squad_uuid]

    from app.database.crud.user import lock_user_for_pricing

    db_user = await lock_user_for_pricing(db, db_user.id)

    balance = db_user.balance_kopeks
    available_periods = sorted(settings.get_available_subscription_periods(), reverse=True)

    subscription_service = SubscriptionService()

    # Найти максимальный период <= баланса
    best_period = None
    best_price = 0
    best_pricing = None  # Cache pricing result for reuse in finalize()

    # PricingEngine — единый расчёт для всех поверхностей (и продление, и новая подписка).
    from app.services.pricing_engine import pricing_engine

    renewal_service = SubscriptionRenewalService() if subscription else None

    try:
        for period in available_periods:
            if subscription:
                pricing_result = await pricing_engine.calculate_renewal_price(db, subscription, period, user=db_user)
                price = pricing_result.final_total
            else:
                new_pricing = await pricing_engine.calculate_classic_new_subscription_price(
                    db,
                    period,
                    connected_squads,
                    traffic_limit_gb,
                    device_limit,
                    user=db_user,
                )
                price = new_pricing.final_total
            if price <= balance:
                best_period = period
                best_price = price
                best_pricing = pricing_result if subscription else None
                break

        if not best_period:
            # Показать сколько не хватает для минимального периода
            min_period = min(available_periods) if available_periods else 30
            if subscription:
                min_pricing = await pricing_engine.calculate_renewal_price(db, subscription, min_period, user=db_user)
                min_price = min_pricing.final_total
            else:
                min_new_pricing = await pricing_engine.calculate_classic_new_subscription_price(
                    db,
                    min_period,
                    connected_squads,
                    traffic_limit_gb,
                    device_limit,
                    user=db_user,
                )
                min_price = min_new_pricing.final_total
            missing = min_price - balance
            await callback.answer(
                texts.t('INSUFFICIENT_FUNDS_DETAILED', f'❌ Недостаточно средств. Не хватает {missing // 100} ₽'),
                show_alert=True,
            )
            return
    except Exception as e:
        logger.error('Ошибка расчёта стоимости при активации', error=e)
        await callback.answer('❌ Ошибка расчёта стоимости', show_alert=True)
        return

    try:
        if subscription:
            # Продление существующей подписки (reuse cached pricing from loop above)
            if best_pricing is None:
                raise ValueError('best_pricing is None despite best_period being set')
            pricing = best_pricing

            await renewal_service.finalize(
                db,
                db_user,
                subscription,
                pricing,
                description=f'Автоматическое продление на {best_period} дней',
                payment_method=PaymentMethod.BALANCE,
            )

            await callback.answer(
                texts.t(
                    'ACTIVATION_SUCCESS',
                    f'✅ Подписка продлена на {best_period} дней за {pricing.final_total // 100} ₽!',
                ),
                show_alert=True,
            )
        else:
            # Списать баланс ДО создания подписки (чтобы не было orphaned subscription при неудаче)
            consume_promo = get_user_active_promo_discount_percent(db_user) > 0
            success = await subtract_user_balance(
                db,
                db_user,
                best_price,
                f'Активация подписки на {best_period} дней',
                mark_as_paid_subscription=True,
                consume_promo_offer=consume_promo,
            )
            if not success:
                await callback.answer('❌ Недостаточно средств', show_alert=True)
                return

            # Создание новой подписки
            new_subscription = await create_paid_subscription(
                db,
                db_user.id,
                best_period,
                traffic_limit_gb=traffic_limit_gb,
                device_limit=device_limit,
                connected_squads=connected_squads,
                update_server_counters=True,
            )

            # Создать пользователя в RemnaWave
            await subscription_service.create_remnawave_user(db, new_subscription)

            # Создать транзакцию
            await create_transaction(
                db=db,
                user_id=db_user.id,
                type=TransactionType.SUBSCRIPTION_PAYMENT,
                amount_kopeks=best_price,
                description=f'Активация подписки на {best_period} дней',
                payment_method=PaymentMethod.BALANCE,
            )

            await callback.answer(
                texts.t(
                    'ACTIVATION_SUCCESS', f'✅ Подписка активирована на {best_period} дней за {best_price // 100} ₽!'
                ),
                show_alert=True,
            )

    except Exception as e:
        user_id_display = db_user.telegram_id or db_user.email or f'#{db_user.id}'
        logger.error('Ошибка автоматической активации для', user_id_display=user_id_display, error=e)
        await db.rollback()
        await callback.answer(
            texts.t('ACTIVATION_ERROR', '❌ Ошибка активации. Попробуйте позже.'),
            show_alert=True,
        )


def register_handlers(dp: Dispatcher):
    dp.callback_query.register(handle_back_to_menu, F.data == 'back_to_menu')

    dp.callback_query.register(
        handle_profile_unavailable,
        F.data == 'menu_profile_unavailable',
    )

    dp.callback_query.register(show_service_rules, F.data == 'menu_rules')

    dp.callback_query.register(
        show_info_menu,
        F.data == 'menu_info',
    )

    dp.callback_query.register(
        show_promo_groups_info,
        F.data == 'menu_info_promo_groups',
    )

    dp.callback_query.register(
        show_faq_pages,
        F.data == 'menu_faq',
    )

    dp.callback_query.register(
        show_faq_page,
        F.data.startswith('menu_faq_page:'),
    )

    dp.callback_query.register(
        show_privacy_policy,
        F.data == 'menu_privacy_policy',
    )

    dp.callback_query.register(
        show_privacy_policy,
        F.data.startswith('menu_privacy_policy:'),
    )

    dp.callback_query.register(
        show_public_offer,
        F.data == 'menu_public_offer',
    )

    dp.callback_query.register(
        show_public_offer,
        F.data.startswith('menu_public_offer:'),
    )

    dp.callback_query.register(show_language_menu, F.data == 'menu_language')

    dp.callback_query.register(process_language_change, F.data.startswith('language_select:'), StateFilter(None))

    dp.callback_query.register(handle_add_traffic, F.data == 'buy_traffic')

    dp.callback_query.register(add_traffic, F.data.startswith('add_traffic_'))

    dp.callback_query.register(handle_activate_button, F.data == 'activate_button')
