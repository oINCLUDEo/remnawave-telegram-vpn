"""API of the Ulya app, mounted at /app/v1.

Rules the released apps rely on: money is in kopeks, sizes in bytes, time in UTC;
an error is always {"error": {"code", "retry_after"}}; fields are added, never removed or renamed.
"""

import asyncio
import hashlib
import secrets
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal

import structlog
from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field
from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.cabinet.ip_utils import get_client_ip
from app.config import settings
from app.database.crud.device_name import (
    DEVICE_NAME_MAX,
    device_key,
    device_title,
    get_device_names,
    set_device_name,
)
from app.database.crud.tariff import get_tariffs_for_user
from app.database.crud.user import get_user_by_id
from app.database.database import AsyncSessionLocal
from app.database.models import AppDevice, Subscription, SubscriptionStatus, Tariff, User, UserStatus
from app.services.app_login_service import APP_LOGIN_PREFIX, APP_LOGIN_TTL, check_attempt, start_attempt
from app.services.pricing_engine import pricing_engine
from app.services.remnawave_service import RemnaWaveService
from app.services.subscription_service import next_traffic_reset_at
from app.utils.cache import RateLimitCache


logger = structlog.get_logger(__name__)

PANEL_TIMEOUT = 8  # seconds, the app itself waits for 10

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


# ---------- signing in


class LoginStart(BaseModel):
    hwid: str = Field(min_length=8, max_length=128)
    platform: Literal['windows', 'android']
    model: str = Field(min_length=1, max_length=60)
    secret_hash: str = Field(pattern=r'^[0-9a-f]{64}$')


class LoginCheck(BaseModel):
    attempt_id: str = Field(min_length=16, max_length=64)
    secret: str = Field(min_length=32, max_length=128)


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
async def login_check(body: LoginCheck, db: Db) -> dict[str, Any]:
    await _limit(body.attempt_id, 'login_check', 60, 60)
    attempt = await check_attempt(body.attempt_id, body.secret)
    if attempt['status'] != 'confirmed':
        return {'status': attempt['status']}

    device_key = secrets.token_urlsafe(32)
    # One row per person and device: signing in again replaces the key, the old one stops working.
    await db.execute(
        insert(AppDevice)
        .values(user_id=attempt['user_id'], hwid=attempt['hwid'], key_hash=_hash(device_key))
        .on_conflict_do_update(index_elements=['user_id', 'hwid'], set_={'key_hash': _hash(device_key)})
    )
    await db.commit()
    logger.info('App login', user_id=attempt['user_id'], platform=attempt['platform'])
    return {'status': 'ok', 'device_key': device_key}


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
    elif sub and (sub.is_trial or not sub.tariff_id):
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
        'account': {'name': user.full_name},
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
    }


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
