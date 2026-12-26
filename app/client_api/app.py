"""API of the Ulya app, mounted at /app/v1.

Rules the released apps rely on: money is in kopeks, sizes in bytes, time in UTC;
an error is always {"error": {"code", "retry_after"}}; fields are added, never removed or renamed.
"""

import asyncio
import hashlib
import secrets
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from ipaddress import ip_address
from typing import Annotated, Any, Literal
from uuid import UUID

import structlog
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import BufferedInputFile
from fastapi import Depends, FastAPI, Path, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field
from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.cabinet.ip_utils import get_client_ip
from app.cabinet.services.email_service import email_service
from app.config import settings
from app.database.crud.device_name import (
    DEVICE_NAME_MAX,
    device_key,
    device_title,
    get_device_names,
    set_device_name,
)
from app.database.crud.tariff import get_tariffs_for_user
from app.database.crud.ticket import TicketCRUD, TicketMessageCRUD
from app.database.crud.user import get_user_by_email, get_user_by_id, lock_user_for_pricing
from app.database.database import AsyncSessionLocal
from app.database.models import (
    AppDevice,
    AppOrder,
    AppTrial,
    Subscription,
    SubscriptionStatus,
    Tariff,
    Ticket,
    TicketMessage,
    TicketStatus,
    User,
    UserStatus,
)
from app.handlers.text_intents import STALE_ANSWER_DAYS, _ticket_title
from app.handlers.tickets import notify_admins_about_new_ticket, notify_admins_about_ticket_reply
from app.services.admin_notification_service import AdminNotificationService, NotificationCategory
from app.services.app_guest_service import (
    add_email,
    create_guest,
    guests_allowed,
    is_guest,
    join,
    open_trial,
    tell_panel,
)
from app.services.app_login_service import (
    APP_LOGIN_PREFIX,
    APP_LOGIN_TTL,
    APP_MAIL_TTL,
    check_attempt,
    check_code,
    send_code_letter,
    start_attempt,
    start_mail_attempt,
)
from app.services.app_order_service import (
    OPEN,
    apply_order,
    can_buy,
    check_order,
    create_order,
    in_background,
    make_invoice,
    purchase_offers,
    renewal_offers,
)
from app.services.maintenance_service import maintenance_service
from app.services.pricing_engine import pricing_engine
from app.services.remnawave_service import RemnaWaveService
from app.services.subscription_service import next_traffic_reset_at
from app.utils.cache import RateLimitCache, cache, cache_key
from app.utils.validators import validate_email


logger = structlog.get_logger(__name__)

PANEL_TIMEOUT = 8  # seconds, the app itself waits for 10
SUPPORT_MESSAGES = 100  # the latest ones, older are in the bot
PICTURE_LIMIT = 10 * 1024 * 1024  # as much as Telegram takes for a photo
PICTURE_TIMEOUT = 40  # seconds, the app waits for 60

client_app = FastAPI(title='Ulya app API', version='1', docs_url=None, redoc_url=None, openapi_url=None)


# ---------- errors


class ApiError(Exception):
    def __init__(self, status: int, code: str, retry_after: int | None = None):
        self.status, self.code, self.retry_after = status, code, retry_after


def _error(status: int, code: str, retry_after: int | None = None) -> JSONResponse:
    headers = {'Retry-After': str(retry_after)} if retry_after else None
    return JSONResponse({'error': {'code': code, 'retry_after': retry_after}}, status, headers)


@client_app.exception_handler(ApiError)
async def _api_error(_: Request, e: ApiError) -> JSONResponse:
    return _error(e.status, e.code, e.retry_after)


@client_app.exception_handler(RequestValidationError)
async def _bad_request(_: Request, __: RequestValidationError) -> JSONResponse:
    return _error(400, 'bad_request')  # the details would repeat the keys from the request


@client_app.exception_handler(Exception)
async def _crash(request: Request, e: Exception) -> JSONResponse:
    logger.error('App API failed', path=request.url.path, error=e)
    return _error(503, 'try_later')


# ---------- who is asking


async def get_db() -> AsyncIterator[AsyncSession]:
    async with AsyncSessionLocal() as db:
        yield db


Db = Annotated[AsyncSession, Depends(get_db)]


def _hash(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


async def _limit(who: str, action: str, limit: int, window: int, *, fail_closed: bool = True) -> None:
    # Keyed by device or attempt, not by address: our people come through a dozen of our own VPN servers.
    if await RateLimitCache.is_ip_rate_limited(who, f'app_{action}', limit, window, fail_closed=fail_closed):
        raise ApiError(429, 'too_many', window)


async def anonymous(request: Request) -> None:
    await _limit(get_client_ip(request), 'anonymous', 3000, 60)


async def signed_in(
    db: Db, key: Annotated[HTTPAuthorizationCredentials | None, Depends(HTTPBearer(auto_error=False))]
) -> tuple[AppDevice, User]:
    device = key and await db.scalar(select(AppDevice).where(AppDevice.key_hash == _hash(key.credentials)))
    user = device and await get_user_by_id(db, device.user_id)
    if not user or user.status == UserStatus.DELETED.value:
        raise ApiError(401, 'device_revoked')
    if user.status != UserStatus.ACTIVE.value:
        raise ApiError(403, 'account_blocked')
    return device, user


Me = Annotated[tuple[AppDevice, User], Depends(signed_in)]


async def signed_in_before(
    db: Db, key: Annotated[HTTPAuthorizationCredentials | None, Depends(HTTPBearer(auto_error=False))]
) -> User | None:
    """The person whose key came with a sign-in: they add an e-mail or Telegram. A dead key must not stop them."""
    try:
        return (await signed_in(db, key))[1]
    except ApiError:
        return None


Before = Annotated[User | None, Depends(signed_in_before)]


# ---------- signing in


class Device(BaseModel):
    hwid: str = Field(min_length=8, max_length=128)
    platform: Literal['windows', 'android']
    model: str = Field(min_length=1, max_length=60)


class LoginStart(Device):
    secret_hash: str = Field(pattern=r'^[0-9a-f]{64}$')


class LoginCheck(BaseModel):
    attempt_id: str = Field(min_length=16, max_length=64)
    secret: str = Field(min_length=32, max_length=128)


class MailStart(LoginStart):
    email: str = Field(max_length=255)


class MailCode(LoginCheck):
    code: str = Field(pattern=r'^[0-9]{6}$')


async def _let_in(db: AsyncSession, user_id: int, hwid: str, platform: str) -> dict[str, Any]:
    device_key = secrets.token_urlsafe(32)
    # One row per person and device: signing in again replaces the key, the old one stops working.
    await db.execute(
        insert(AppDevice)
        .values(user_id=user_id, hwid=hwid, key_hash=_hash(device_key))
        .on_conflict_do_update(index_elements=['user_id', 'hwid'], set_={'key_hash': _hash(device_key)})
    )
    await db.commit()
    logger.info('App login', user_id=user_id, platform=platform)
    return {'status': 'ok', 'device_key': device_key}


async def _join(db: AsyncSession, mine: User, other_id: int) -> None:
    if not await join(db, mine, await get_user_by_id(db, other_id)):
        raise ApiError(409, 'other_account')
    await db.commit()
    in_background(tell_panel(other_id))


@client_app.post('/login/guest', dependencies=[Depends(anonymous)])
async def login_guest(body: Device, request: Request, db: Db) -> dict[str, Any]:
    """«Забрать 3 дня»: no Telegram, no e-mail. The same device always comes back to the same guest."""
    await _limit(_hash(body.hwid), 'login', 5, 600)
    if trial := await db.get(AppTrial, body.hwid):
        user = await get_user_by_id(db, trial.user_id) if trial.user_id else None
        # An account with an e-mail or Telegram opens only by them: a device number is not a secret.
        if not user or not is_guest(user) or user.status != UserStatus.ACTIVE.value:
            raise ApiError(409, 'trial_used')
        return await _let_in(db, user.id, body.hwid, body.platform)

    if not guests_allowed():
        raise ApiError(403, 'not_allowed')
    ip = get_client_ip(request)
    if not ip_address(ip).is_private:  # a proxy that is not in CABINET_TRUSTED_PROXIES hides everybody behind itself
        await _limit(ip, 'guest', 20, 86400)
    await _limit('all', 'guest', settings.APP_GUEST_DAILY_LIMIT, 86400)
    user_id = await create_guest(db, body.hwid)
    if not user_id:
        raise ApiError(503, 'try_later')
    # Usually the link is ready before the answer. When the panel is slow, /state gets it a little later.
    await asyncio.wait({in_background(open_trial(user_id))}, timeout=PANEL_TIMEOUT)
    return await _let_in(db, user_id, body.hwid, body.platform)


async def _behind(db: AsyncSession, email: str, mine: User | None) -> User | None:
    """The account a code from this mailbox opens: its owner's, or the one of the person who is adding it."""
    if mine and mine.email_verified and mine.email.lower() != email:
        raise ApiError(409, 'other_account')
    owner = await get_user_by_email(db, email)
    if owner and owner.status == UserStatus.DELETED.value:
        # Deleting an account leaves the address on it, and nobody could sign in or add it any more.
        owner.email, owner.email_verified = None, False
        await db.flush()
        owner = None
    if not owner:
        return mine
    # An address nobody has confirmed could have been written into a stranger's account by mistake or on purpose.
    return owner if owner.email_verified or (mine and mine.id == owner.id) else None


@client_app.post('/login/email', dependencies=[Depends(anonymous)])
async def login_email(body: MailStart, mine: Before, db: Db) -> dict[str, Any]:
    """The answer is the same whether we know the mailbox or not. The letter says the rest to its owner."""
    email = body.email.strip().lower()
    if not validate_email(email):
        raise ApiError(400, 'bad_email')
    if not email_service.is_configured():
        raise ApiError(503, 'try_later')
    await _limit(_hash(body.hwid), 'login', 5, 600)
    await _limit(_hash(email), 'letter', 5, 3600)
    await _limit(_hash(email), 'letter_day', 10, 86400)
    known = await _behind(db, email, mine)
    try:
        attempt_id, code = await start_mail_attempt(body.hwid, body.platform, email, body.secret_hash)
    except RuntimeError as e:
        raise ApiError(503, 'try_later') from e
    in_background(asyncio.to_thread(send_code_letter, email, code if known else None))
    return {'attempt_id': attempt_id, 'expires_in': APP_MAIL_TTL}


@client_app.post('/login/email/confirm', dependencies=[Depends(anonymous)])
async def login_email_confirm(body: MailCode, mine: Before, db: Db) -> dict[str, Any]:
    attempt = await check_code(body.attempt_id, body.secret, body.code)
    if isinstance(attempt, str):
        return {'status': attempt}
    user = await _behind(db, attempt['email'], mine)
    if not user:
        return {'status': 'wrong'}  # the letter had no code, so this one was guessed
    if mine and mine.id != user.id:
        await _join(db, mine, user.id)
    elif not user.email_verified:
        add_email(user, attempt['email'])
        await db.commit()
        in_background(tell_panel(user.id))
    return await _let_in(db, user.id, attempt['hwid'], attempt['platform'])


@client_app.post('/login/telegram', dependencies=[Depends(anonymous)])
async def login_start(body: LoginStart) -> dict[str, Any]:
    await _limit(_hash(body.hwid), 'login', 5, 600)
    bot_username = settings.get_bot_username()
    if not bot_username:
        raise ApiError(503, 'try_later')
    try:
        attempt_id, number = await start_attempt(body.hwid, body.platform, body.model, body.secret_hash)
    except RuntimeError as e:
        raise ApiError(503, 'try_later') from e
    return {
        'attempt_id': attempt_id,
        'number': number,
        'bot_url': f'https://t.me/{bot_username}?start={APP_LOGIN_PREFIX}{attempt_id}',
        'expires_in': APP_LOGIN_TTL,
    }


@client_app.post('/login/telegram/check', dependencies=[Depends(anonymous)])
async def login_check(body: LoginCheck, mine: Before, db: Db) -> dict[str, Any]:
    await _limit(body.attempt_id, 'login_check', 60, 60)
    attempt = await check_attempt(body.attempt_id, body.secret)
    if attempt['status'] != 'confirmed':
        return {'status': attempt['status']}
    if mine and mine.id != attempt['user_id'] and not mine.telegram_id:
        await _join(db, mine, attempt['user_id'])
    return await _let_in(db, attempt['user_id'], attempt['hwid'], attempt['platform'])


@client_app.delete('/session')
async def logout(me: Me, db: Db) -> dict[str, Any]:
    await db.delete(me[0])
    await db.commit()
    return {}


# ---------- the subscription


def _plan(user: User, sub: Subscription | None, now: datetime) -> dict[str, Any]:
    """What the person has and what the main button does. The first matching row wins, see API.md, section 6."""
    end = sub.end_date if sub else None
    telegram_until = None
    if not sub or sub.status == SubscriptionStatus.PENDING.value:
        status, vpn_off, action, end = 'none', 'no_plan', 'choose', None
    elif sub.status == SubscriptionStatus.DISABLED.value and end > now:
        status, vpn_off, action = 'disabled', 'disabled', 'support'
    elif end <= now:
        status, vpn_off, action = 'ended', 'term', 'renew'
        if sub.reserve_access_granted_at:
            until = sub.reserve_access_granted_at + timedelta(days=settings.RESERVE_GRACE_DAYS)
            if until > now:
                status, vpn_off, telegram_until = 'telegram_only', None, until
    elif sub.status == SubscriptionStatus.LIMITED.value:
        status, vpn_off, action = 'active', 'gb', 'choose'
    else:
        status, vpn_off, action = 'active', None, 'renew'

    if user.restriction_subscription or user.restriction_topup:
        action = 'support'
    elif sub and sub.is_daily_tariff:
        action = 'bot'
    elif sub and status != 'disabled' and (sub.is_trial or not sub.tariff_id):
        action = 'choose'  # a trial and a subscription without a tariff can only be replaced, not renewed
    return {
        'status': status,
        'vpn_off': vpn_off,
        'action': action,
        'paid_until': end,
        'days_left': max(0, (end - now).days) if end else None,
        'telegram_until': telegram_until,
        'devices': (sub.device_limit or None) if end else None,
        'trial': bool(sub and sub.is_trial),
    }


async def _month_price(tariff: Tariff | None, user: User, devices: int | None = None) -> int | None:
    """A month at this person's usual price. The personal offer is left out: it works only once."""
    if not tariff or tariff.is_daily or '30' not in (tariff.period_prices or {}):
        return None
    price = await pricing_engine.calculate_tariff_purchase_price(tariff, 30, device_limit=devices, user=user)
    return price.base_price + price.devices_price


async def _bigger_plan(db: AsyncSession, user: User, sub: Subscription | None) -> dict[str, Any] | None:
    """The nearest tariff with more devices that this person can buy, None when there is nowhere to grow."""
    if not settings.is_tariffs_mode() or not sub or not sub.device_limit or user.restriction_subscription:
        return None
    group = pricing_engine.resolve_promo_group(user)
    found = [
        (t.device_limit, price)
        for t in await get_tariffs_for_user(db, group.id if group else None)
        if t.device_limit > sub.device_limit and (price := await _month_price(t, user))
    ]
    if not found:
        return None
    devices, price = min(found)
    return {'devices': devices, 'month_price_kopeks': price}


@client_app.get('/state')
async def state(me: Me, db: Db) -> dict[str, Any]:
    """Everything the main screen needs. Reads only our database, so it answers when the panel does not."""
    user, sub, now = me[1], me[1].subscription, datetime.now(UTC)
    gb = 1024**3
    return {
        'server_time': now,
        # A guest has neither and has to be reminded in the app itself. Their name is made up, don't show it.
        'account': {
            'name': user.full_name,
            'has_telegram': bool(user.telegram_id),
            'has_email': bool(user.email and user.email_verified),
        },
        'plan': {
            **_plan(user, sub, now),
            'month_price_kopeks': await _month_price(sub.tariff, user, sub.device_limit) if sub else None,
            'bigger': await _bigger_plan(db, user, sub),
        },
        'white_lists': {
            'limit_bytes': sub.traffic_limit_gb * gb,
            'used_bytes': int((sub.traffic_used_gb or 0) * gb),
            'resets_at': next_traffic_reset_at(sub.tariff, now),
        }
        if sub and sub.traffic_limit_gb
        else None,
        'subscription': {'url': sub.subscription_url} if sub and sub.subscription_url else None,
        'order': await _last_order(db, me[0]),
    }


# ---------- paying


class NewOrder(BaseModel):
    order_id: UUID
    kind: Literal['renew', 'buy']
    plan_id: str | None = Field(default=None, max_length=12)  # which tariff to buy; a renewal keeps its own
    days: int = Field(ge=1, le=3660)
    price_kopeks: int = Field(ge=0)
    to_pay_kopeks: int = Field(ge=0)


def _renewable(user: User, sub: Subscription | None) -> bool:
    return (
        settings.is_yookassa_enabled()
        and bool(sub and sub.tariff)
        and _plan(user, sub, datetime.now(UTC))['action'] == 'renew'
    )


async def _for_sale(db: AsyncSession, user: User) -> list[dict[str, Any]]:
    """More time on one's own tariff, or every tariff for a person who has not paid yet. Nothing means «on the site»."""
    sub, now = user.subscription, datetime.now(UTC)
    if _renewable(user, sub):
        return [
            {
                'id': str(sub.tariff_id),
                'current': True,
                'devices': sub.device_limit,
                'white_lists_gb': sub.traffic_limit_gb or None,
                'offers': await renewal_offers(db, user, sub),
            }
        ]
    if (
        not settings.is_yookassa_enabled()
        or not settings.is_tariffs_mode()
        or settings.is_multi_tariff_enabled()
        or _plan(user, sub, now)['action'] != 'choose'
        or not can_buy(sub, now)
    ):
        return []
    group = pricing_engine.resolve_promo_group(user)
    found = [
        {
            'id': str(t.id),
            'current': False,
            'devices': t.device_limit or None,
            'white_lists_gb': t.traffic_limit_gb or None,
            'offers': await purchase_offers(db, user, sub, t),
        }
        for t in await get_tariffs_for_user(db, group.id if group else None)
        if not t.is_daily
    ]
    return [plan for plan in found if plan['offers']]


def _order(o: AppOrder) -> dict[str, Any]:
    short = f'{settings.CABINET_URL.rstrip("/")}/api/app/v1/p/{o.code}' if settings.CABINET_URL else None
    return {
        'order_id': o.id,
        'kind': o.kind,
        'plan_id': str(o.tariff_id),
        'status': 'waiting' if o.status == 'created' else o.status,  # without pay_url the app repeats its request
        'reason': o.reason,
        'days': o.days,
        'price_kopeks': o.price_kopeks,
        'to_pay_kopeks': o.to_pay_kopeks,
        'pay_url': o.pay_url,
        'qr_url': short if o.pay_url else None,  # the same page, but the shorter the address, the easier the code reads
        # In seconds: clocks on computers are often wrong.
        'expires_in': max(0, int((o.expires_at - datetime.now(UTC)).total_seconds())),
        'paid_until': o.paid_until,
    }


async def _last_order(db: AsyncSession, device: AppDevice) -> dict[str, Any] | None:
    """What this device has not finished: the app was closed while the bank was thinking."""
    order = await db.scalar(
        select(AppOrder)
        .where(
            AppOrder.user_id == device.user_id,
            AppOrder.hwid == device.hwid,
            AppOrder.created_at > datetime.now(UTC) - timedelta(days=1),  # older news about the money help nobody
        )
        .order_by(AppOrder.created_at.desc())
        .limit(1)
    )
    return _order(order) if order and order.status not in ('done', 'failed') else None


@client_app.get('/plans')
async def plans(me: Me, db: Db) -> dict[str, Any]:
    return {'plans': await _for_sale(db, me[1])}


@client_app.post('/orders')
async def new_order(body: NewOrder, me: Me, db: Db) -> dict[str, Any]:
    """Safe to repeat with the same number: one order, one invoice."""
    device, order_id = me[0], str(body.order_id)
    await _limit(str(device.user_id), 'order', 30, 3600)
    # Till the commit nobody else moves the balance or uses up the discount.
    user = await lock_user_for_pricing(db, device.user_id)
    order = await db.get(AppOrder, order_id)
    if order:
        if order.user_id != user.id:
            raise ApiError(404, 'not_found')
        asked = (body.kind, body.plan_id or str(order.tariff_id), body.days, body.price_kopeks, body.to_pay_kopeks)
        if (order.kind, str(order.tariff_id), order.days, order.price_kopeks, order.to_pay_kopeks) != asked:
            raise ApiError(409, 'order_id_reused')
        await db.commit()  # lets the person go: ahead is a request to the bank
    else:
        if body.kind == 'buy' and not body.plan_id:
            raise ApiError(400, 'bad_request')
        # Money must have an owner: the account of a guest lives only as long as the app is on this device.
        if not user.telegram_id and not (user.email and user.email_verified):
            raise ApiError(409, 'need_email')
        for_sale = await _for_sale(db, user)
        if not for_sale:
            raise ApiError(403, 'not_allowed')
        wanted = (body.kind, body.days, body.price_kopeks, body.to_pay_kopeks)
        plan_id, offer = next(
            (
                (plan['id'], o)
                for plan in for_sale
                for o in plan['offers']
                if (o['kind'], o['days'], o['price_kopeks'], o['to_pay_kopeks']) == wanted
                and body.plan_id in (None, plan['id'])
            ),
            (None, None),
        )
        if not offer:
            raise ApiError(409, 'price_changed')
        order = await create_order(db, order_id, user, device.hwid, user.subscription, int(plan_id), offer)
    if order.status in OPEN and not order.to_pay_kopeks:
        await apply_order(order_id)
    elif order.status == 'created':
        await make_invoice(db, order, user)
    await db.refresh(order)
    return _order(order)


@client_app.get('/orders/{order_id}')
async def order_status(order_id: UUID, me: Me, db: Db) -> dict[str, Any]:
    order = await db.get(AppOrder, str(order_id))
    if not order or order.user_id != me[1].id:
        raise ApiError(404, 'not_found')
    unfinished = order.status in (*OPEN, 'paid')
    if unfinished and not await RateLimitCache.is_ip_rate_limited(order.id, 'app_order_check', 1, 5):
        # YooKassa's notification usually comes first. The check goes on by itself when the bank is slow.
        await asyncio.wait({in_background(check_order(order.id))}, timeout=3)
        await db.refresh(order)
    return _order(order)


@client_app.get('/p/{code}', dependencies=[Depends(anonymous)])
async def pay_page(code: Annotated[str, Path(max_length=16)], db: Db) -> Response:
    """The address in the QR code. A phone opens it, so a dead one answers with words."""
    order = await db.scalar(select(AppOrder).where(AppOrder.code == code))
    if order and order.status == 'waiting' and order.pay_url:
        return RedirectResponse(order.pay_url, 302, headers={'Cache-Control': 'no-store'})
    return PlainTextResponse('Этот код больше не действует. Вернитесь в Ulya и начните оплату ещё раз.', 404)


# ---------- devices


def _panel_uuid(user: User) -> str | None:
    sub = user.subscription
    return sub.remnawave_uuid if settings.is_multi_tariff_enabled() and sub else user.remnawave_uuid


async def _panel_devices(user: User) -> list[dict[str, Any]]:
    uuid = _panel_uuid(user)
    if not uuid:
        return []
    await _limit(str(user.id), 'devices', 30, 60, fail_closed=False)
    try:
        async with asyncio.timeout(PANEL_TIMEOUT), RemnaWaveService().get_api_client() as api:
            return (await api.get_user_devices_all(uuid)).get('devices', [])
    except Exception as e:
        logger.warning('App API: the panel gave no devices', user_id=user.id, error=e)
        raise ApiError(503, 'try_later') from e


def _client_name(user_agent: str | None) -> str:
    name = (user_agent or '').split('/')[0].strip().lower()
    return name if name in ('ulya', 'happ', 'incy') else 'other'


async def _hwid(user: User, device_id: str) -> str:
    for d in await _panel_devices(user):
        if d.get('hwid') and device_key(d['hwid']) == device_id:
            return d['hwid']
    raise ApiError(404, 'not_found')


@client_app.get('/devices')
async def devices(me: Me, db: Db) -> dict[str, Any]:
    device, user = me
    rows = await _panel_devices(user)
    names = await get_device_names(db, user.id)
    rows.sort(key=lambda d: d.get('updatedAt') or '', reverse=True)
    return {
        'limit': (user.subscription.device_limit or None) if user.subscription else None,
        'devices': [
            {
                'id': device_key(d['hwid']),
                'name': device_title(d, names),
                'model': d.get('deviceModel') or '',
                'platform': (d.get('platform') or '').lower(),
                'app': _client_name(d.get('userAgent')),
                'last_seen': d.get('updatedAt'),
                'this': d['hwid'] == device.hwid,
            }
            for d in rows
            if d.get('hwid')
        ],
    }


class DeviceRename(BaseModel):
    name: str = Field(max_length=DEVICE_NAME_MAX)  # empty gives the device its own name back


@client_app.patch('/devices/{device_id}')
async def rename_device(device_id: str, body: DeviceRename, me: Me, db: Db) -> dict[str, Any]:
    user = me[1]
    await set_device_name(db, user.id, await _hwid(user, device_id), ' '.join(body.name.split()) or None)
    return {}


@client_app.delete('/devices/{device_id}')
async def remove_device(device_id: str, me: Me, db: Db) -> dict[str, Any]:
    user = me[1]
    hwid = await _hwid(user, device_id)
    async with RemnaWaveService().get_api_client() as api:
        if not await api.remove_device(_panel_uuid(user), hwid):
            raise ApiError(503, 'try_later')
    await db.execute(delete(AppDevice).where(AppDevice.user_id == user.id, AppDevice.hwid == hwid))
    await db.commit()
    return {}


# ---------- support


def _message(m: TicketMessage, t: Ticket) -> dict[str, Any]:
    return {
        'id': m.id,
        'ticket_id': t.id,  # where one question ends and the next begins: the app greets at each
        'started_in_app': t.from_app,  # the app's greeting promised its report; in the bot there was none
        'from_support': m.is_from_admin,
        'text': m.message_text,
        'photo': bool(m.has_media) and m.media_type == 'photo',  # GET /support/picture/{id}
        'file': bool(m.has_media) and m.media_type != 'photo',  # anything else is only in Telegram
        'at': m.created_at,
    }


@client_app.get('/support')
async def support(me: Me, db: Db, after: int = 0) -> dict[str, Any]:
    """One conversation made of all the person's questions, those asked in the bot and in the cabinet included."""
    user = me[1]
    await _limit(str(user.id), 'support', 60, 60, fail_closed=False)
    found = await db.execute(
        select(TicketMessage, Ticket)
        .join(TicketMessage.ticket)
        .where(Ticket.user_id == user.id, TicketMessage.id > after)
        .order_by(TicketMessage.id.desc())
        .limit(SUPPORT_MESSAGES)
    )
    ticket, stale = await _question(db, user.id)
    return {
        'messages': [_message(m, t) for m, t in reversed(found.all())],
        'current_ticket_id': ticket.id if ticket and not stale else None,  # null: the next message starts a new one
    }


async def _question(db: AsyncSession, user_id: int) -> tuple[Ticket | None, bool]:
    """The question a new message goes into, and whether support answered it days ago: then a new one starts."""
    active = [TicketStatus.OPEN.value, TicketStatus.ANSWERED.value, TicketStatus.PENDING.value]
    ticket = next(iter(await TicketCRUD.get_user_tickets_by_statuses(db, user_id, active, limit=1)), None)
    days_ago = datetime.now(UTC) - timedelta(days=STALE_ANSWER_DAYS)
    return ticket, bool(ticket and ticket.is_answered and ticket.updated_at < days_ago)


@client_app.get('/support/picture/{ticket_message_id}')
async def picture(ticket_message_id: int, me: Me, db: Db) -> Response:
    """A picture from the person's own conversation. Telegram keeps the file."""
    user = me[1]
    await _limit(str(user.id), 'picture_get', 120, 600, fail_closed=False)
    file_id = await db.scalar(
        select(TicketMessage.media_file_id)
        .join(TicketMessage.ticket)
        .where(TicketMessage.id == ticket_message_id, Ticket.user_id == user.id, TicketMessage.media_type == 'photo')
    )
    if not file_id:
        raise ApiError(404, 'not_found')
    bot = maintenance_service._bot
    if not bot:
        raise ApiError(503, 'try_later')
    async with asyncio.timeout(PICTURE_TIMEOUT):
        content = (await bot.download(file_id)).read()
    return Response(content, media_type='image/jpeg')  # Telegram turns every photo into this


@client_app.put('/support/picture/{message_id}')
async def keep_picture(
    message_id: Annotated[str, Path(min_length=16, max_length=64)], request: Request, me: Me, db: Db
) -> dict[str, Any]:
    """The picture comes before its message, as raw bytes. The message then finds it by the same message_id."""
    user_id = me[1].id
    await _limit(str(user_id), 'picture_put', 20, 600)
    if await TicketCRUD.is_user_globally_blocked(db, user_id):
        raise ApiError(403, 'not_allowed')
    await db.rollback()  # a slow upload must not hold a database connection
    content = bytearray()
    async for part in request.stream():
        content += part
        if len(content) > PICTURE_LIMIT:
            raise ApiError(413, 'too_big')
    if not content:
        raise ApiError(400, 'bad_picture')  # Telegram would refuse it as «our side», and the app would retry forever
    # Like in the cabinet: the admin chat, or else the first admin, stores the file, and we keep its id.
    bot, group = maintenance_service._bot, settings.get_admin_notifications_chat_id()
    chat_id = group or next(iter(settings.get_admin_ids()), None)
    if not bot or not chat_id:
        raise ApiError(503, 'try_later')
    topic = AdminNotificationService(bot)._resolve_topic_id(NotificationCategory.TICKETS) if group else None
    try:
        async with asyncio.timeout(PICTURE_TIMEOUT):
            sent = await bot.send_photo(
                chat_id,
                BufferedInputFile(bytes(content), 'ulya.png'),
                message_thread_id=topic,
                disable_notification=True,
            )
    except TelegramBadRequest as e:
        logger.warning('Telegram refused a picture from the app', user_id=user_id, error=e)
        # PHOTO_INVALID_DIMENSIONS, IMAGE_PROCESS_FAILED: the picture itself. Anything else is on our side, so try later.
        bad = any(reason in str(e) for reason in ('PHOTO_', 'IMAGE_'))
        raise (ApiError(400, 'bad_picture') if bad else ApiError(503, 'try_later')) from e
    if not await cache.set(cache_key('app_picture', user_id, message_id), sent.photo[-1].file_id, 86400):
        raise ApiError(503, 'try_later')
    return {}


class SupportMessage(BaseModel):
    message_id: str = Field(min_length=16, max_length=64)  # made up by the app, so a repeated request adds nothing
    text: str = Field(default='', max_length=4000)  # the app stops at 2000 letters, an emoji can be several
    picture: bool = False  # already sent with the same message_id


@client_app.post('/support')
async def write_to_support(body: SupportMessage, me: Me, db: Db) -> dict[str, Any]:
    """The message goes into the open question or starts a new one, like «Отправить в поддержку» in the bot."""
    user, text = me[1], body.text.strip()
    sent = cache_key('app_support', user.id, body.message_id)
    if (message_id := await cache.get(sent)) and (message := await db.get(TicketMessage, message_id)):
        return {'message': _message(message, await db.get(Ticket, message.ticket_id))}
    await _limit(str(user.id), 'support_write', 20, 600)
    file_id = await cache.get(cache_key('app_picture', user.id, body.message_id)) if body.picture else None
    if body.picture and not file_id:
        raise ApiError(409, 'no_picture')  # the app sends it again
    if not text and not file_id:
        raise ApiError(400, 'bad_request')
    if await TicketCRUD.is_user_globally_blocked(db, user.id):
        raise ApiError(403, 'not_allowed')

    ticket, stale = await _question(db, user.id)
    if ticket and ticket.is_user_reply_blocked:
        raise ApiError(403, 'not_allowed')  # as in the bot: support closed this question for replies
    if stale:
        await TicketCRUD.close_ticket(db, ticket.id)  # answered days ago: this is about something else
        ticket = None

    media = {'media_type': 'photo', 'media_file_id': file_id, 'media_caption': text or None} if file_id else {}
    if added := ticket is not None:
        message = await TicketMessageCRUD.add_message(db, ticket.id, user.id, text, **media)
    else:
        ticket = await TicketCRUD.create_ticket(
            db, user.id, _ticket_title(text) or 'Скриншот', text, from_app=True, **media
        )
        message = await TicketMessageCRUD.get_first_message(db, ticket.id)
    # Remembered before Telegram is told: that can be slow, and the app would send the message again.
    await cache.set(sent, message.id, 86400)
    asyncio.create_task(_tell_admins(ticket, added, text, file_id), name=f'app-support-{message.id}')
    return {'message': _message(message, ticket)}


async def _tell_admins(ticket: Ticket, added: bool, text: str, file_id: str | None) -> None:
    """After the app got its answer: the person does not wait for the admin chat. Own session, as in admin_tariffs."""
    async with AsyncSessionLocal() as db:  # both notifications catch their own errors
        if added:
            await notify_admins_about_ticket_reply(
                ticket, text, db, media_file_id=file_id, media_type='photo' if file_id else None
            )
        else:
            await notify_admins_about_new_ticket(ticket, db)


class Report(BaseModel):
    text: str = Field(min_length=1, max_length=300_000)  # the app has already removed addresses and site names


@client_app.post('/report')
async def report(body: Report, me: Me) -> dict[str, Any]:
    """A trouble report goes to the admin chat. 503 tells the app to try again later."""
    user = me[1]
    await _limit(str(user.id), 'report', 5, 3600)
    bot = maintenance_service._bot
    try:
        async with asyncio.timeout(PANEL_TIMEOUT):
            sent = bool(bot) and await AdminNotificationService(bot).send_app_report(user, body.text)
    except TimeoutError:
        sent = False
    if not sent:
        raise ApiError(503, 'try_later')
    return {}
