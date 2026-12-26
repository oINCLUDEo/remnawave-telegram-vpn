"""Renewals and first tariffs paid right in the Ulya app.

An order is written before the invoice and keeps its price: a person pays what they were shown. The money lands
on the balance like any top-up (payment/yookassa.py), then apply_order() charges the order's price and gives the
days in one transaction, so there are either both or neither. An order that no longer fits leaves the money
on the balance.

    created -> waiting -> done
                       -> failed            canceled, expired or replaced; money that still comes is applied anyway
                       -> paid              the money came, applying it broke: tried again, five times at most
                       -> money_on_balance  the money came, but the order does not fit any more
"""

import asyncio
import secrets
from collections.abc import Coroutine
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog
from sqlalchemy import Select, and_, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.config import settings
from app.database.crud.server_squad import get_all_server_squads
from app.database.crud.subscription import (
    create_paid_subscription,
    extend_subscription,
    kept_on_tariff_change,
    restore_reserve_grace_if_active,
)
from app.database.crud.transaction import create_transaction, emit_transaction_side_effects
from app.database.crud.user import get_user_by_id, lock_user_for_pricing, subtract_user_balance
from app.database.database import AsyncSessionLocal
from app.database.models import (
    AppOrder,
    PaymentMethod,
    Subscription,
    SubscriptionStatus,
    Tariff,
    Transaction,
    TransactionType,
    User,
    YooKassaPayment,
)
from app.services.maintenance_service import maintenance_service
from app.services.payment_service import PaymentService
from app.services.pricing_engine import RenewalPricing, pricing_engine
from app.services.purchase_messages import build_subscription_ready_message
from app.services.subscription_renewal_service import with_admin_notification_service
from app.services.subscription_service import SubscriptionService
from app.utils.message_patch import send_banner_message
from app.utils.pricing_utils import balance_covers_price


logger = structlog.get_logger(__name__)

ORDER_TTL = timedelta(minutes=30)  # how long the app shows the code
LATE_MONEY = timedelta(days=7)  # how long an invoice of a closed order is still asked about
ATTEMPTS = 5
OPEN = ('created', 'waiting')

_tasks: set[asyncio.Task] = set()  # asyncio itself keeps only weak references


def in_background(work: Coroutine[Any, Any, None]) -> asyncio.Task:
    task = asyncio.create_task(work)
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return task


# ---------- what to offer


def through_bank(price: int, balance: int) -> int:
    """YooKassa takes no less than its minimum: then a part of the balance, or the difference, stays on the balance."""
    return 0 if balance >= price else max(price - balance, settings.YOOKASSA_MIN_AMOUNT_KOPEKS)


def _periods(tariff: Tariff) -> list[int]:
    return sorted(int(days) for days in tariff.period_prices or {})


async def renewal_offers(db: AsyncSession, user: User, sub: Subscription) -> list[dict[str, Any]]:
    """More time on the person's own tariff, priced by the same engine as in the bot and on the site."""
    prices = {
        days: await pricing_engine.calculate_renewal_price(db, sub, days, user=user) for days in _periods(sub.tariff)
    }
    return _offers('renew', prices, user, max(sub.end_date, datetime.now(UTC)))


async def purchase_offers(
    db: AsyncSession, user: User, sub: Subscription | None, tariff: Tariff
) -> list[dict[str, Any]]:
    """A tariff for somebody on the trial or without a subscription. The dates are those of extend_subscription()."""
    prices = {
        days: await pricing_engine.calculate_tariff_purchase_price(tariff, days, user=user)
        for days in _periods(tariff)
    }
    start = now = datetime.now(UTC)
    if sub and sub.tariff_id == tariff.id:
        start = max(sub.end_date, now)
    elif sub:
        start = now + await kept_on_tariff_change(db, sub, now)
    return _offers('buy', prices, user, start)


def _offers(kind: str, prices: dict[int, RenewalPricing], user: User, start: datetime) -> list[dict[str, Any]]:
    balance = max(0, user.balance_kopeks)
    month = prices[30].final_total if 30 in prices else 0
    offers = []
    for days, pricing in prices.items():
        if pricing.original_total <= 0:
            continue
        price = pricing.final_total
        to_pay = through_bank(price, balance)
        offers.append(
            {
                'kind': kind,
                'days': days,
                'price_kopeks': price,
                'save_kopeks': max(0, month * days // 30 - price),
                'personal_discount': pricing.promo_offer_discount > 0,  # works once
                'to_pay_kopeks': to_pay,
                'from_balance_kopeks': max(0, price - to_pay),
                'balance_after_kopeks': balance + to_pay - price,
                'until': start + timedelta(days=days),
            }
        )
    return offers


# ---------- an order and its invoice


async def create_order(
    db: AsyncSession,
    order_id: str,
    user: User,
    hwid: str,
    sub: Subscription | None,
    tariff_id: int,
    offer: dict[str, Any],
) -> AppOrder:
    """The caller holds the lock on the person: the price and the balance in the offer are still true."""
    now = datetime.now(UTC)
    await db.execute(  # one code on the screen, one order; an order from another device goes on by itself
        update(AppOrder)
        .where(AppOrder.user_id == user.id, AppOrder.hwid == hwid, AppOrder.status.in_(OPEN))
        .values(status='failed', reason='replaced')
    )
    order = AppOrder(
        id=order_id,
        user_id=user.id,
        hwid=hwid,
        kind=offer['kind'],
        subscription_id=sub.id if sub else None,
        tariff_id=tariff_id,
        days=offer['days'],
        price_kopeks=offer['price_kopeks'],
        to_pay_kopeks=offer['to_pay_kopeks'],
        personal_discount=offer['personal_discount'],
        status='created',
        attempts=0,
        code=secrets.token_urlsafe(6),
        created_at=now,
        expires_at=now + ORDER_TTL,
    )
    db.add(order)
    await db.commit()
    logger.info('App order', order_id=order_id, user_id=user.id, kind=order.kind, days=order.days)
    return order


async def _payment(db: AsyncSession, order: AppOrder) -> YooKassaPayment | None:
    # Found by the mark on the payment itself: it survives a stop between the invoice and our record of it.
    return await db.scalar(
        select(YooKassaPayment).where(
            YooKassaPayment.user_id == order.user_id,
            YooKassaPayment.metadata_json['app_order_id'].as_string() == order.id,
        )
    )


def _name(order: AppOrder) -> str:
    return 'Покупка подписки' if order.kind == 'buy' else 'Продление подписки'


async def make_invoice(db: AsyncSession, order: AppOrder, user: User) -> None:
    """The number of the order is YooKassa's idempotence key: asked again, it gives the same invoice."""
    payment = await _payment(db, order)
    url = payment.confirmation_url if payment else None
    if not payment:
        who = f'ID {user.telegram_id}' if user.telegram_id else f'U{user.id}'  # for the receipts, as in the bot
        made = await PaymentService().create_yookassa_payment(
            db=db,
            user_id=user.id,
            amount_kopeks=order.to_pay_kopeks,
            description=settings.get_custom_payment_description(f'{_name(order)} на {order.days} дней ({who})'),
            metadata={'app_order_id': order.id, 'purpose': 'app_order'},
            idempotence_key=order.id,
        )
        url = made and made['confirmation_url']
    if url:  # without it the order stays as it is, and the app asks again
        await db.execute(
            update(AppOrder)
            .where(AppOrder.id == order.id, AppOrder.status == 'created')
            .values(status='waiting', pay_url=url)
        )
        await db.commit()


# ---------- the money has come


def can_buy(sub: Subscription | None, now: datetime) -> bool:
    """Not for a paid subscription that still goes on: changing its tariff is another thing, with another price."""
    return not sub or (
        (sub.is_trial or not sub.tariff_id or sub.end_date <= now) and sub.status != SubscriptionStatus.PENDING.value
    )


def _why_not(
    order: AppOrder, user: User, sub: Subscription | None, tariff: Tariff | None, now: datetime
) -> str | None:
    if order.kind == 'buy':
        fits = tariff and tariff.is_active and can_buy(sub, now)
    else:
        fits = sub and sub.tariff_id == order.tariff_id and sub.status != SubscriptionStatus.PENDING.value
    if not fits:
        return 'plan_changed'
    if user.restriction_subscription or (
        sub and sub.status == SubscriptionStatus.DISABLED.value and sub.end_date > now
    ):
        return 'not_allowed'
    if not balance_covers_price(user.balance_kopeks, order.price_kopeks):
        return 'balance_spent'
    return None


async def _give_tariff(
    db: AsyncSession, user_id: int, sub: Subscription | None, tariff: Tariff, days: int
) -> Subscription:
    squads = list(tariff.allowed_squads or [])
    if not squads:  # an empty list means every server
        servers, _count = await get_all_server_squads(db, available_only=True, limit=10000)
        squads = [s.squad_uuid for s in servers if s.squad_uuid and s.squad_uuid != settings.RESERVE_SQUAD_UUID]
    plan = {
        'tariff_id': tariff.id,
        'traffic_limit_gb': tariff.traffic_limit_gb,
        'device_limit': tariff.device_limit,
        'connected_squads': squads,
        'commit': False,
    }
    if sub:
        return await extend_subscription(db, sub, days, **plan)  # the same link: nothing to set up again
    return await create_paid_subscription(db, user_id, days, **plan)


async def apply_order(order_id: str) -> bool:
    """Spend the money on the balance on the order. Any number of calls gives the days once. True when it is done."""
    async with AsyncSessionLocal() as db:
        try:
            order = await db.get(AppOrder, order_id)
            if not order:
                return False
            user = await lock_user_for_pricing(db, order.user_id)  # the person first, then the order: as in new_order
            await db.refresh(order, with_for_update=True)
            if order.status in ('done', 'money_on_balance'):
                return order.status == 'done'
            buying = order.kind == 'buy'
            which = [Subscription.user_id == user.id]
            if not buying:  # a purchase looks at what the person has now: the accounts may have been joined meanwhile
                which.append(Subscription.id == order.subscription_id)
            sub = await db.scalar(
                select(Subscription)
                .where(*which)
                .order_by(Subscription.end_date.desc())
                .limit(1)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            tariff = await db.get(Tariff, order.tariff_id)
            now = datetime.now(UTC)
            if reason := _why_not(order, user, sub, tariff, now):
                order.status, order.reason = 'money_on_balance', reason
                await db.commit()
                logger.warning('App order does not fit, the money is on the balance', order_id=order_id, reason=reason)
                return False

            text = f'{_name(order)} на {order.days} дней в приложении Ulya'
            if not await subtract_user_balance(
                db,
                user,
                order.price_kopeks,
                text,
                consume_promo_offer=order.personal_discount,
                mark_as_paid_subscription=True,
                commit=False,
            ):
                raise RuntimeError('the balance was not charged')
            transaction = await create_transaction(
                db,
                user.id,
                TransactionType.SUBSCRIPTION_PAYMENT,
                order.price_kopeks,
                text,
                PaymentMethod.BALANCE,
                commit=False,
            )
            old_end = sub.end_date if sub else now
            was_trial = bool(sub and sub.is_trial)
            was_off = old_end <= now or sub.status in (
                SubscriptionStatus.EXPIRED.value,
                SubscriptionStatus.DISABLED.value,
                SubscriptionStatus.LIMITED.value,
            )
            new_squads = bool(sub and restore_reserve_grace_if_active(sub)) or buying
            if buying:
                sub = await _give_tariff(db, user.id, sub, tariff, order.days)
            else:
                await extend_subscription(db, sub, order.days, commit=False)
            sub.panel_retry_since = now  # should the bot stop right here, the monitoring loop tells the panel
            order.status, order.reason = 'done', None
            order.subscription_id, order.paid_until = sub.id, sub.end_date
            await db.commit()
        except Exception as e:
            await db.rollback()
            logger.error('App order was not applied', order_id=order_id, error=e)
            await _try_later(db, order_id)
            return False

    reset_traffic = buying or (was_off and settings.RESET_TRAFFIC_ON_PAYMENT)  # a bought tariff starts from zero
    in_background(_finish(order_id, transaction.id, old_end, reset_traffic, new_squads, was_trial))
    return True


async def _try_later(db: AsyncSession, order_id: str) -> None:
    order = await db.get(AppOrder, order_id, with_for_update=True, populate_existing=True)
    if not order or order.status in ('done', 'money_on_balance'):
        return
    order.attempts += 1
    gave_up = order.attempts >= ATTEMPTS
    order.status, order.reason = ('money_on_balance', 'error') if gave_up else ('paid', None)
    await db.commit()
    if gave_up:
        logger.critical(
            'Paid in the app, but the days were not given: the money is on the balance',
            order_id=order_id,
            user_id=order.user_id,
        )


async def _finish(
    order_id: str, transaction_id: int, old_end: datetime, reset_traffic: bool, new_squads: bool, was_trial: bool
) -> None:
    """The panel and the messages. The app already knows that it is paid and does not wait for them."""
    try:
        async with AsyncSessionLocal() as db:
            order = await db.get(AppOrder, order_id)
            user = await get_user_by_id(db, order.user_id)
            transaction = await db.get(Transaction, transaction_id)
            sub = await db.scalar(
                select(Subscription)
                .options(selectinload(Subscription.tariff))
                .where(Subscription.id == order.subscription_id)
            )
            in_panel = sub.remnawave_uuid if settings.is_multi_tariff_enabled() else user.remnawave_uuid
            buying = order.kind == 'buy'
            reset = {'reset_traffic': reset_traffic, 'reset_reason': 'app order'}
            try:
                if in_panel:
                    await SubscriptionService().update_remnawave_user(db, sub, sync_squads=new_squads, **reset)
                else:
                    await SubscriptionService().create_remnawave_user(db, sub, **reset)
            except Exception as e:
                logger.error('App order: the panel will get it later', order_id=order_id, error=e)

            await emit_transaction_side_effects(
                db,
                transaction,
                amount_kopeks=order.price_kopeks,
                user_id=user.id,
                type=TransactionType.SUBSCRIPTION_PAYMENT,
                payment_method=PaymentMethod.BALANCE,
                description=transaction.description,
            )
            bot = maintenance_service._bot
            if bot and user.telegram_id:
                try:
                    message, keyboard = build_subscription_ready_message(
                        user,
                        sub,
                        renewed=not buying,
                        price_kopeks=order.price_kopeks,
                        topup_kopeks=order.to_pay_kopeks,
                    )
                    await send_banner_message(
                        bot,
                        banner='success',
                        chat_id=user.telegram_id,
                        text=message,
                        reply_markup=keyboard,
                        parse_mode='HTML',
                    )
                except Exception as e:
                    logger.warning('App order: no message to the person', order_id=order_id, error=e)
            if buying:
                await with_admin_notification_service(
                    lambda service: service.send_subscription_purchase_notification(
                        db,
                        user,
                        sub,
                        transaction,
                        order.days,
                        was_trial_conversion=was_trial,
                        amount_kopeks=order.price_kopeks,
                        purchase_type='first_purchase',
                        source='Приложение Ulya',
                    )
                )
            else:
                await with_admin_notification_service(
                    lambda service: service.send_subscription_extension_notification(
                        db, user, sub, transaction, order.days, old_end, balance_after=user.balance_kopeks
                    )
                )
    except Exception as e:
        logger.error('App order: done, but not everyone was told', order_id=order_id, error=e)


# ---------- the money nobody told us about


def paying_now() -> Select:
    """People with a code on the screen: auto-renewal must not spend the money their order counts on."""
    return select(AppOrder.user_id).where(
        or_(AppOrder.status == 'paid', and_(AppOrder.status.in_(OPEN), AppOrder.expires_at > datetime.now(UTC)))
    )


async def check_order(order_id: str) -> None:
    """Ask YooKassa about the invoice: its notification can be late or lost."""
    async with AsyncSessionLocal() as db:
        order = await db.get(AppOrder, order_id)
        if not order or order.status in ('done', 'money_on_balance'):
            return
        if order.status == 'paid' or not order.to_pay_kopeks:
            await apply_order(order_id)
            return
        payment = await _payment(db, order)
        if payment and not payment.transaction_id:
            # When the money is there, this puts it on the balance and applies the order, just as a notification does.
            await PaymentService(maintenance_service._bot).get_yookassa_payment_status(db, payment.id)
            await db.refresh(payment)
        if payment and payment.transaction_id:
            await apply_order(order_id)
            return
        canceled = bool(payment and payment.status == 'canceled')
        if canceled or order.expires_at <= datetime.now(UTC):
            await db.execute(
                update(AppOrder)
                .where(AppOrder.id == order_id, AppOrder.status.in_((*OPEN, 'failed')))
                .values(status='failed', reason='canceled' if canceled else 'expired')
            )
            await db.commit()


async def watch_orders() -> None:
    """Every half a minute the open orders, every ten minutes also closed ones that can still be paid."""
    passes = 0
    while True:
        try:
            which = [AppOrder.status.in_((*OPEN, 'paid'))]
            if passes % 20 == 0:
                which.append(
                    and_(
                        AppOrder.status == 'failed',
                        AppOrder.reason != 'canceled',
                        AppOrder.created_at > datetime.now(UTC) - LATE_MONEY,
                    )
                )
            async with AsyncSessionLocal() as db:
                ids = list(await db.scalars(select(AppOrder.id).where(or_(*which))))
            for order_id in ids:
                try:
                    await check_order(order_id)
                except Exception as e:
                    logger.error('App order was not checked', order_id=order_id, error=e)
        except Exception as e:
            logger.error('App orders were not checked', error=e)
        passes += 1
        await asyncio.sleep(30)
