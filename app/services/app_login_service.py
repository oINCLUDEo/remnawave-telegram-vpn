"""Signing in to the Ulya app through the bot or with a code from a letter.

1. The app starts an attempt and shows a t.me link (or its QR code).
2. The person opens the link, the bot shows three numbers, they press the one from the app.
3. The app polls with a secret only it knows and gets its device key.

The number is there for a stranger's link: pressing «Start» on it must not let the stranger in.

With e-mail: the app starts an attempt, the letter brings six digits, the app sends them back with its secret.
"""

import hashlib
import hmac
import secrets
import time
from typing import Any

import structlog

from app.cabinet.services.email_service import email_service
from app.utils.cache import RateLimitCache, cache, cache_key


logger = structlog.get_logger(__name__)

APP_LOGIN_PREFIX = 'app_'
APP_LOGIN_TTL = 300  # the person has 5 minutes to press the number
APP_LOGIN_DONE_TTL = 120  # the app has 2 minutes to pick up the answer
APP_MAIL_TTL = 600  # letters are slower than messages
APP_MAIL_TRIES = 5


def _key(attempt_id: str) -> str:
    return cache_key('app_login', attempt_id)


def attempt_from_payload(payload: str | None) -> str | None:
    """Attempt id from «/start app_…», None for any other payload."""
    return payload.removeprefix(APP_LOGIN_PREFIX) if payload and payload.startswith(APP_LOGIN_PREFIX) else None


async def start_attempt(hwid: str, platform: str, model: str, secret_hash: str) -> tuple[str, int]:
    """Returns the attempt id and the number to show in the app."""
    attempt_id = secrets.token_hex(10)
    numbers = secrets.SystemRandom().sample(range(10, 100), 3)
    number = secrets.choice(numbers)
    stored = await cache.set(
        _key(attempt_id),
        {
            'status': 'waiting',
            'number': number,
            'numbers': numbers,
            'hwid': hwid,
            'platform': platform,
            'model': model,
            'secret_hash': secret_hash,
            'expires': int(time.time()) + APP_LOGIN_TTL,
        },
        expire=APP_LOGIN_TTL,
    )
    if not stored:
        raise RuntimeError('App login attempt is not stored')
    return attempt_id, number


async def open_attempt(attempt_id: str, telegram_id: int) -> dict[str, Any] | str:
    """The person pressed «Start». Returns the attempt, 'expired' or 'too_many'."""
    data = await cache.get(_key(attempt_id))
    if not isinstance(data, dict) or data.get('status') not in ('waiting', 'asked'):
        return 'expired'
    if data['status'] == 'waiting':
        if await RateLimitCache.is_rate_limited(telegram_id, 'app_login', 3, 3600, fail_closed=True):
            return 'too_many'
        data['status'] = 'asked'
        await cache.set(_key(attempt_id), data, expire=max(1, data['expires'] - int(time.time())))
    return data


async def answer_attempt(attempt_id: str, number: int | None, telegram_id: int, user_id: int) -> str:
    """The person pressed a number (None for «Это не я»). Returns 'ok', 'denied' or 'expired'."""
    data = await cache.getdel(_key(attempt_id))
    if not isinstance(data, dict):
        return 'expired'
    if data.get('status') != 'asked':  # a second press: the finished attempt goes back for the app to pick up
        await cache.set(_key(attempt_id), data, expire=APP_LOGIN_DONE_TTL)
        return 'expired'
    right = number is not None and number == data['number']
    data['status'] = 'confirmed' if right else 'denied'
    data['user_id'] = user_id if right else None
    await cache.set(_key(attempt_id), data, expire=APP_LOGIN_DONE_TTL)
    if right:
        await RateLimitCache.reset_rate_limit(telegram_id, 'app_login')  # only failed attempts count
    logger.info('App login answered', user_id=user_id, confirmed=right)
    return 'ok' if right else 'denied'


async def check_attempt(attempt_id: str, secret: str) -> dict[str, Any]:
    """The app asks how its attempt is doing. A confirmed one is handed out once."""
    expired = {'status': 'expired'}
    data = await cache.get(_key(attempt_id))
    if not isinstance(data, dict):
        return expired
    if not hmac.compare_digest(hashlib.sha256(secret.encode()).hexdigest(), data['secret_hash']):
        return expired  # the same answer as for a wrong attempt id
    if data['status'] == 'confirmed':
        data = await cache.getdel(_key(attempt_id))
        return data if isinstance(data, dict) else expired
    return {'status': data['status']}


# ---------- with a code from a letter


def _mail_key(attempt_id: str) -> str:
    return cache_key('app_mail', attempt_id)


async def start_mail_attempt(hwid: str, platform: str, email: str, secret_hash: str) -> tuple[str, str]:
    """Returns the attempt id and the code for the letter."""
    attempt_id = secrets.token_hex(10)
    code = f'{secrets.randbelow(1_000_000):06}'
    stored = await cache.set(
        _mail_key(attempt_id),
        {'code': code, 'email': email, 'hwid': hwid, 'platform': platform, 'secret_hash': secret_hash},
        expire=APP_MAIL_TTL,
    )
    if not stored:
        raise RuntimeError('App mail attempt is not stored')
    return attempt_id, code


async def check_code(attempt_id: str, secret: str, code: str) -> dict[str, Any] | str:
    """Returns the attempt, once, or 'wrong' or 'expired'."""
    data = await cache.get(_mail_key(attempt_id))
    if not isinstance(data, dict):
        return 'expired'
    if not hmac.compare_digest(hashlib.sha256(secret.encode()).hexdigest(), data['secret_hash']):
        return 'expired'
    # Counted before the code is compared: guesses sent all at once get no more tries than one by one.
    if await RateLimitCache.is_ip_rate_limited(
        attempt_id, 'app_mail_code', APP_MAIL_TRIES, APP_MAIL_TTL, fail_closed=True
    ):
        return 'expired'
    if not hmac.compare_digest(code, data['code']):
        return 'wrong'
    data = await cache.getdel(_mail_key(attempt_id))
    return data if isinstance(data, dict) else 'expired'


def send_code_letter(email: str, code: str | None) -> None:
    """Blocks, so call it in a thread. Without a code it tells why there is none: the app must not say it itself."""
    if code:
        subject = f'Код Ulya: {code}'
        body = f"""
<p>Код для приложения Ulya:</p>
<p style="font-size:32px;font-weight:bold;letter-spacing:6px;margin:16px 0">{code}</p>
<p>Введите его там, где вы его запросили. Он действует {APP_MAIL_TTL // 60} минут.</p>
<p>Если вы ничего не запрашивали, просто удалите это письмо и никому не говорите код.</p>"""
    else:
        subject = 'Вход в Ulya'
        body = """
<p>Вы хотели войти в Ulya с этой почтой, но к ней не привязана ни одна подписка.</p>
<p>Если вы здесь впервые, вернитесь в приложение и нажмите «Забрать 3 дня».</p>
<p>Если подписка у вас уже есть, войдите через Telegram или напишите в поддержку.</p>
<p>Если это были не вы, просто удалите это письмо.</p>"""
    email_service.send_email(
        email,
        subject,
        f'<div style="font-family:Arial,sans-serif;font-size:16px;line-height:1.5;color:#111113">{body}\n</div>',
    )
