"""Общие инструменты платёжного сервиса.

В этом модуле собраны методы, которые нужны всем платёжным каналам:
построение клавиатур, базовые уведомления и стандартная обработка
успешных платежей.
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy import select
from sqlalchemy.exc import MissingGreenlet
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database.crud.user import get_user_by_telegram_id
from app.database.database import AsyncSessionLocal, get_db
from app.localization.texts import get_texts
from app.services.user_cart_service import user_cart_service
from app.utils.payment_logger import payment_logger as logger


class PaymentCommonMixin:
    """Mixin с базовой логикой, которую используют остальные платёжные блоки."""

    async def build_topup_success_keyboard(self, user: Any) -> InlineKeyboardMarkup:
        """The next step after a top-up: buy or renew the subscription, and the main menu."""
        _, keyboard = await build_topup_success_message(user, 0)
        return keyboard

    async def _send_payment_success_notification(
        self,
        telegram_id: int | None,
        amount_kopeks: int,
        user: Any | None = None,
        *,
        db: AsyncSession | None = None,
        payment_method_title: str | None = None,
    ) -> None:
        """Отправляет пользователю уведомление об успешном платеже."""
        # Lazy import to avoid circular dependency
        from app.cabinet.routes.websocket import notify_user_balance_topup

        # Send WebSocket notification to cabinet frontend (works for both Telegram and email-only users)
        user_id = getattr(user, 'id', None) if user else None
        if user_id:
            try:
                # Get new balance from user
                new_balance = getattr(user, 'balance_kopeks', 0)
                await notify_user_balance_topup(
                    user_id=user_id,
                    amount_kopeks=amount_kopeks,
                    new_balance_kopeks=new_balance,
                    description=payment_method_title or '',
                )
            except Exception as ws_error:
                logger.warning(
                    'Не удалось отправить WS уведомление о пополнении баланса для user_id',
                    user_id=user_id,
                    ws_error=ws_error,
                )

        if not getattr(self, 'bot', None):
            # Если бот не передан (например, внутри фоновых задач), уведомление пропускаем.
            return

        # Skip email-only users (no telegram_id)
        if not telegram_id:
            return

        user_snapshot = await self._ensure_user_snapshot(
            telegram_id,
            user,
            db=db,
        )

        try:
            # The method is not repeated: the user has just chosen it.
            message, keyboard = await build_topup_success_message(user_snapshot, amount_kopeks)

            from app.utils.message_patch import send_banner_message

            await send_banner_message(
                self.bot,
                banner='success',
                chat_id=telegram_id,
                text=message,
                parse_mode='HTML',
                reply_markup=keyboard,
            )
        except Exception as error:
            logger.error('Ошибка отправки уведомления пользователю', telegram_id=telegram_id, error=error)

    async def _ensure_user_snapshot(
        self,
        telegram_id: int | None,
        user: Any | None,
        *,
        db: AsyncSession | None = None,
    ) -> Any | None:
        """Гарантирует, что данные пользователя пригодны для построения клавиатуры."""

        def _build_snapshot(source: Any | None) -> SimpleNamespace | None:
            if source is None:
                return None

            subs = getattr(source, 'subscriptions', None) or []
            active_sub = next(
                (s for s in subs if getattr(s, 'is_active', False)),
                None,
            )
            subscription_snapshot = None

            if active_sub is not None:
                subscription_snapshot = SimpleNamespace(
                    is_trial=getattr(active_sub, 'is_trial', False),
                    is_active=getattr(active_sub, 'is_active', False),
                    actual_status=getattr(active_sub, 'actual_status', None),
                )

            return SimpleNamespace(
                id=getattr(source, 'id', None),
                telegram_id=getattr(source, 'telegram_id', None),
                language=getattr(source, 'language', 'ru'),
                subscription=subscription_snapshot,
            )

        try:
            snapshot = _build_snapshot(user)
        except MissingGreenlet:
            snapshot = None

        if snapshot is not None:
            return snapshot

        fetch_session = db

        if fetch_session is not None:
            try:
                fetched_user = await get_user_by_telegram_id(fetch_session, telegram_id)
                return _build_snapshot(fetched_user)
            except Exception as fetch_error:
                logger.warning(
                    'Не удалось обновить пользователя из переданной сессии',
                    telegram_id=telegram_id,
                    fetch_error=fetch_error,
                )

        try:
            async for db_session in get_db():
                fetched_user = await get_user_by_telegram_id(db_session, telegram_id)
                return _build_snapshot(fetched_user)
        except Exception as fetch_error:
            logger.warning(
                'Не удалось получить пользователя для уведомления', telegram_id=telegram_id, fetch_error=fetch_error
            )

        return None

    async def process_successful_payment(
        self,
        payment_id: str,
        amount_kopeks: int,
        user_id: int,
        payment_method: str,
    ) -> bool:
        """Общая точка учёта успешных платежей (используется провайдерами при необходимости)."""
        try:
            logger.info(
                'Обработан успешный платеж ₽, пользователь , метод',
                payment_id=payment_id,
                amount_kopeks=amount_kopeks / 100,
                user_id=user_id,
                payment_method=payment_method,
            )
            return True
        except Exception as error:
            logger.error('Ошибка обработки платежа', payment_id=payment_id, error=error)
            return False


async def build_topup_success_message(user: Any, amount_kopeks: int) -> tuple[str, InlineKeyboardMarkup]:
    """One message after a top-up by any method: the amount, the new balance and the next step.

    The next step follows the subscription: no paid subscription means
    "Купить подписку", a paid one means "Продлить подписку". When autopay is on
    and the balance covers the renewal there is nothing to do, so a line says
    so instead of a button.

    *user* may be a detached user or a snapshot, so the user is read again in
    its own session.
    """
    from app.database.crud.user import get_user_by_id
    from app.keyboards.icons import STYLE_PAY, icon_button, tg_emoji
    from app.utils.formatters import format_human_date
    from app.utils.pricing_utils import balance_covers_price
    from app.utils.subscription_utils import autopay_renewal_date, get_renewal_price

    language = getattr(user, 'language', None) or 'ru'
    balance = None
    covered_renewal_date = None
    next_button: InlineKeyboardButton | None = None
    vpn_off = False

    user_id = getattr(user, 'id', None)
    if user_id:
        try:
            async with AsyncSessionLocal() as session:
                fresh_user = await get_user_by_id(session, user_id)
                if fresh_user:
                    language = fresh_user.language or language
                    balance = fresh_user.balance_kopeks
                    texts = get_texts(language)
                    subscription = next(
                        (sub for sub in fresh_user.subscriptions or [] if sub.is_active and not sub.is_trial),
                        None,
                    )
                    # Out of mobile gigabytes: renewing would not bring them back, a bigger tariff does.
                    limited = next(
                        (
                            sub
                            for sub in fresh_user.subscriptions or []
                            if sub.actual_status == 'limited' and not sub.is_trial
                        ),
                        None,
                    )
                    if subscription is None and limited is not None:
                        vpn_off = True
                        next_button = icon_button(
                            'tariff',
                            texts.t('MAIN_MENU_BTN_CHANGE_TARIFF', 'Сменить тариф'),
                            callback_data='instant_switch',
                            style=STYLE_PAY,
                        )
                    elif subscription is None:
                        next_button = icon_button(
                            'buy',
                            texts.t('MAIN_MENU_BTN_BUY', 'Купить подписку'),
                            callback_data='menu_buy',
                            style=STYLE_PAY,
                        )
                    else:
                        price = None
                        if subscription.autopay_enabled:
                            price = await get_renewal_price(session, subscription, fresh_user)
                        if price is not None and balance_covers_price(balance, price):
                            covered_renewal_date = autopay_renewal_date(subscription)
                        else:
                            extend_callback = (
                                f'se:{subscription.id}' if settings.is_multi_tariff_enabled() else 'subscription_extend'
                            )
                            next_button = icon_button(
                                'renew',
                                texts.t('MAIN_MENU_BTN_RENEW', 'Продлить подписку'),
                                callback_data=extend_callback,
                                style=STYLE_PAY,
                            )
        except Exception as error:
            logger.warning('Не удалось определить следующий шаг после пополнения', user_id=user_id, error=error)

    texts = get_texts(language)
    fmt = settings.format_price
    # «Теперь на балансе» only says something new when there was money before the top-up.
    if balance is None or balance <= amount_kopeks:
        template = texts.t('TOPUP_SUCCESS_SHORT', '{icon} <b>Баланс пополнен на {amount}</b>')
    else:
        template = texts.t('TOPUP_SUCCESS', '{icon} <b>Баланс пополнен на {amount}</b>\nТеперь на балансе {balance}.')
    text = template.format(icon=tg_emoji('balance'), amount=fmt(amount_kopeks), balance=fmt(balance or 0))
    if covered_renewal_date is not None:
        covered = texts.t('TOPUP_SUCCESS_RENEWAL_COVERED', 'Хватит на продление {date}.')
        text += '\n' + covered.format(date=format_human_date(covered_renewal_date, language))
    if vpn_off:
        # Without it a person reads «пополнен» as «работает» and writes «пополнил, а не работает».
        text += '\n\n' + texts.t(
            'TOPUP_SUCCESS_LIMITED_NOTE', 'VPN пока выключен. Он сразу включится после смены тарифа.'
        )

    rows: list[list[InlineKeyboardButton]] = []
    if next_button is not None:
        rows.append([next_button])
    rows.append(
        [InlineKeyboardButton(text=texts.t('MAIN_MENU_BUTTON', '🏠 Главное меню'), callback_data='back_to_menu')]
    )
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


async def build_paid_trial_message(
    db: AsyncSession, user: Any, subscription: Any, paid_kopeks: int
) -> tuple[str, InlineKeyboardMarkup]:
    """The message after a paid trial: until when it works, what was paid and the price after it.

    The price line is left out when the renewal price cannot be worked out.
    """
    from app.keyboards.main_menu import connect_button
    from app.utils.formatters import format_days_declension, format_devices_count, format_human_date
    from app.utils.subscription_utils import get_renewal_price

    language = getattr(user, 'language', None) or 'ru'
    texts = get_texts(language)
    lines = [
        texts.t('PAID_TRIAL_ACTIVATED_TITLE', '🎁 <b>Пробный период до {date}</b>').format(
            date=format_human_date(subscription.end_date, language)
        ),
        texts.t('PAID_TRIAL_ACTIVATED_PAID', '<blockquote>Оплачено {amount} · {devices}</blockquote>').format(
            amount=settings.format_price(paid_kopeks),
            devices=format_devices_count(subscription.device_limit or 1, language),
        ),
    ]

    # Apple asks to say plainly what the subscription costs once the trial ends.
    try:
        price = await get_renewal_price(db, subscription, user)
        tariff = getattr(subscription, 'tariff', None)
        period = (tariff.get_shortest_period() if tariff else None) or 30
    except Exception as error:  # the tariff may not be loaded on this subscription
        logger.warning('Не удалось узнать цену после пробного периода', subscription_id=subscription.id, error=error)
        price = None
    if price is not None:
        price_line = texts.t('PAID_TRIAL_ACTIVATED_PRICE', 'После пробного периода подписка стоит {price} за {period}.')
        period_text = format_days_declension(period, language)
        lines.append(price_line.format(price=settings.format_price(price), period=period_text))

    sub_suffix = f':{subscription.id}' if settings.is_multi_tariff_enabled() else ''
    keyboard = InlineKeyboardMarkup(inline_keyboard=[[connect_button(texts, subscription, sub_suffix=sub_suffix)]])
    return '\n'.join(lines), keyboard


async def send_cart_notification_after_topup(
    user: Any,
    amount_kopeks: int,
    db: AsyncSession,
    bot: Any | None,
) -> bool:
    """Handle saved cart after balance top-up: try auto-purchase, then send notification.

    Returns True when the user already got a message about this top-up: an
    automatic purchase or renewal (its message says how much came in) or the
    saved-cart notice. The caller then skips its own «Баланс пополнен»
    message, so one top-up is one message.
    """
    from aiogram import types

    from app.database.crud.user import get_user_by_id
    from app.services.subscription_auto_purchase_service import (
        auto_purchase_saved_cart_after_topup,
        try_auto_extend_expired_after_topup,
        try_resume_disabled_daily_after_topup,
    )

    # Try to resume DISABLED daily subscription immediately (highest priority)
    try:
        daily_resumed = await try_resume_disabled_daily_after_topup(db, user, bot=bot, topup_kopeks=amount_kopeks)
        if daily_resumed:
            return True
    except Exception as daily_error:
        logger.error(
            'Ошибка авто-возобновления суточной подписки после пополнения',
            user_id=user.id,
            error=daily_error,
            exc_info=True,
        )

    cart_data = await user_cart_service.get_user_cart(user.id)
    # В приоритете всегда сохраненная корзина: она отражает явный выбор пользователя
    # (период/тариф/сумма). Автопродление expired — только когда корзины нет.
    if cart_data:
        cart_total = cart_data.get('total_price', 0)
        if not cart_total:
            logger.warning(
                'Сохраненная корзина найдена, но total_price отсутствует или некорректен',
                user_id=user.id,
                cart_total=cart_total,
            )
            return False

        # Try auto-purchase first
        auto_purchase_success = False
        try:
            auto_purchase_success = await auto_purchase_saved_cart_after_topup(
                db, user, bot=bot, topup_kopeks=amount_kopeks
            )
        except Exception as auto_error:
            logger.error(
                'Ошибка автоматической покупки подписки для пользователя',
                user_id=user.id,
                auto_error=auto_error,
                exc_info=True,
            )

        if auto_purchase_success:
            return True

        if not bot or not getattr(user, 'telegram_id', None):
            return False

        # Refresh balance from DB to account for any changes during auto-purchase attempt
        refreshed_user = await get_user_by_id(db, user.id)
        balance = getattr(refreshed_user or user, 'balance_kopeks', 0)

        texts = get_texts(getattr(user, 'language', 'ru'))
        from app.keyboards.icons import STYLE_PAY, icon_button, tg_emoji
        from app.utils.pricing_utils import shortfall_topup_rubles

        # One message: the top-up and what it means for the saved purchase.
        fmt = settings.format_price
        if balance >= cart_total:
            template = texts.t(
                'BALANCE_TOPPED_UP_CART_SUFFICIENT',
                '{icon} <b>Баланс пополнен на {amount}</b>\nТеперь хватает на подписку за {cart_total}.',
            )
            message_text = template.format(
                icon=tg_emoji('balance'), amount=fmt(amount_kopeks), cart_total=fmt(cart_total)
            )
            next_button = icon_button(
                'buy',
                texts.t('CART_CHECKOUT_BUTTON', 'Оформить подписку'),
                callback_data='return_to_saved_cart',
                style=STYLE_PAY,
            )
        else:
            missing = cart_total - balance
            template = texts.t(
                'BALANCE_TOPPED_UP_CART_INSUFFICIENT',
                '{icon} <b>Баланс пополнен на {amount}</b>\n'
                'Чтобы оформить подписку за {cart_total}, пополните баланс ещё на {missing}.',
            )
            message_text = template.format(
                icon=tg_emoji('balance'), amount=fmt(amount_kopeks), cart_total=fmt(cart_total), missing=fmt(missing)
            )
            topup_rubles = shortfall_topup_rubles(missing)
            next_button = icon_button(
                'balance',
                texts.t('TOPUP_FOR_AMOUNT_BUTTON', 'Пополнить на {amount}').format(amount=fmt(topup_rubles * 100)),
                callback_data=f'balance_topup_amount:{topup_rubles}',
                style=STYLE_PAY,
            )

        sent = False
        try:
            keyboard = types.InlineKeyboardMarkup(
                inline_keyboard=[
                    [next_button],
                    [
                        types.InlineKeyboardButton(
                            text=texts.t('MAIN_MENU_BUTTON', '🏠 Главное меню'),
                            callback_data='back_to_menu',
                        )
                    ],
                ]
            )
            await bot.send_message(
                chat_id=user.telegram_id,
                text=message_text,
                reply_markup=keyboard,
                parse_mode='HTML',
            )
            sent = True
            logger.info('Sent cart notification to user', user_id=user.id)
        except Exception as send_error:
            logger.error(
                'Failed to send cart notification to user',
                user_id=user.id,
                error=send_error,
            )

        return sent

    # Try to auto-extend expired subscription only when there is no saved cart.
    try:
        auto_extended = await try_auto_extend_expired_after_topup(db, user, bot=bot, topup_kopeks=amount_kopeks)
        if auto_extended:
            return True
    except Exception as extend_error:
        logger.error(
            'Ошибка автопродления истёкшей подписки после пополнения',
            user_id=user.id,
            error=extend_error,
            exc_info=True,
        )

    return False


# ---------------------------------------------------------------------------
# Guest purchase fulfillment (shared across all payment providers)
# ---------------------------------------------------------------------------


def _extract_guest_purchase_token(metadata: dict[str, Any] | None) -> str | None:
    """Return the purchase_token if the payment belongs to a guest purchase, else None."""
    if not isinstance(metadata, dict):
        return None
    if metadata.get('purpose') != 'guest_purchase':
        return None
    return metadata.get('purchase_token') or None


async def try_fulfill_guest_purchase(
    db: AsyncSession,
    *,
    metadata: dict[str, Any] | None,
    payment_amount_kopeks: int,
    provider_payment_id: str,
    provider_name: str,
    skip_amount_check: bool = False,
) -> bool | None:
    """Attempt to fulfill a guest purchase detected in payment metadata.

    Args:
        skip_amount_check: If True, skip the webhook/purchase amount comparison.
            Useful for providers like CryptoBot where currency conversion
            introduces imprecision.

    Returns:
        ``True``  -- guest purchase was detected and consumed (fulfilled or queued for retry).
        ``None``  -- this is NOT a guest purchase (caller should proceed normally).
    """
    purchase_token = _extract_guest_purchase_token(metadata)
    if purchase_token is None:
        return None

    from app.database.crud.landing import update_purchase_status
    from app.database.models import GuestPurchase, GuestPurchaseStatus
    from app.services.guest_purchase_service import fulfill_purchase

    try:
        # FOR UPDATE prevents concurrent webhooks from double-processing the same purchase
        result = await db.execute(select(GuestPurchase).where(GuestPurchase.token == purchase_token).with_for_update())
        existing = result.scalars().first()

        # Verify amount (skip for providers with currency conversion imprecision)
        if existing and not skip_amount_check and payment_amount_kopeks != existing.amount_kopeks:
            logger.error(
                'Webhook amount does not match guest purchase amount',
                webhook_kopeks=payment_amount_kopeks,
                purchase_kopeks=existing.amount_kopeks,
                purchase_token_prefix=purchase_token[:5],
                provider=provider_name,
            )
            await update_purchase_status(db, purchase_token, GuestPurchaseStatus.FAILED)
            return True  # consumed, even though failed

        # Idempotency: skip terminal states (and code-only gifts already in PAID)
        if (
            existing
            and existing.status
            in (
                GuestPurchaseStatus.DELIVERED.value,
                GuestPurchaseStatus.PENDING_ACTIVATION.value,
                GuestPurchaseStatus.FAILED.value,
            )
        ) or (
            existing
            and existing.status == GuestPurchaseStatus.PAID.value
            and existing.is_gift
            and not existing.gift_recipient_type
        ):
            logger.info(
                'Guest purchase already in terminal state, skipping',
                purchase_token_prefix=purchase_token[:5],
                status=existing.status,
                provider=provider_name,
            )
            await db.commit()
            return True

        # Mark as PAID (no commit -- let fulfill_purchase do atomic commit)
        await update_purchase_status(
            db,
            purchase_token,
            GuestPurchaseStatus.PAID,
            commit=False,
            payment_id=provider_payment_id,
            paid_at=datetime.now(UTC),
        )

        # Code-only gifts (is_gift=True, no recipient) stay in PAID status
        # — buyer shares the code manually, recipient activates via cabinet/bot
        if existing and existing.is_gift and not existing.gift_recipient_type:
            await db.commit()
            logger.info(
                'Code-only gift marked as PAID, skipping fulfillment',
                purchase_token_prefix=purchase_token[:5],
                provider=provider_name,
            )
            # NaloGO receipt: payment received, fulfillment deferred until code activation
            try:
                await db.refresh(existing)
                if existing.buyer:
                    from app.services.guest_purchase_service import _create_nalogo_receipt_for_purchase

                    await _create_nalogo_receipt_for_purchase(db, existing, existing.buyer)
                else:
                    logger.warning(
                        'Code-only gift has no buyer, skipping NaloGO receipt',
                        purchase_token_prefix=purchase_token[:5],
                        buyer_user_id=existing.buyer_user_id,
                    )
            except Exception:
                logger.exception(
                    'Failed to create NaloGO receipt for code-only gift',
                    purchase_token_prefix=purchase_token[:5],
                )
            return True

        # Fulfill: create user, subscription, deliver (commits on success)
        await fulfill_purchase(db, purchase_token)

        logger.info(
            'Guest purchase fulfilled',
            provider_payment_id=provider_payment_id,
            purchase_token_prefix=purchase_token[:5],
            provider=provider_name,
        )
        return True

    except Exception as guest_error:
        await db.rollback()
        logger.exception(
            'Error fulfilling guest purchase from webhook',
            provider_payment_id=provider_payment_id,
            provider=provider_name,
            error=guest_error,
        )
        # Mark as PAID (not FAILED) so retry_stuck_paid_purchases can pick it up.
        # Use a fresh session to avoid tainted-session issues after rollback.
        # The monitoring service retries PAID purchases every 5 minutes for up to 24 hours.
        try:
            from app.database.database import AsyncSessionLocal

            async with AsyncSessionLocal() as recovery_db:
                # Use FOR UPDATE to prevent TOCTOU race with concurrent webhook.
                row = await recovery_db.execute(
                    select(GuestPurchase).where(GuestPurchase.token == purchase_token).with_for_update()
                )
                current = row.scalars().first()
                if current and current.status in (
                    GuestPurchaseStatus.PENDING.value,
                    GuestPurchaseStatus.PAID.value,
                ):
                    current.status = GuestPurchaseStatus.PAID.value
                    current.payment_id = provider_payment_id
                    current.paid_at = datetime.now(UTC)
                    await recovery_db.commit()
        except Exception:
            logger.exception('Failed to mark guest purchase as PAID for retry')
        return True
