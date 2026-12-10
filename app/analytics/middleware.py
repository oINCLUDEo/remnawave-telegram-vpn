"""Where the events come from: every incoming update, every message the bot sends or edits, blocks.

One outer middleware on updates sees all of them before routing and throttling, so fast repeated presses
are recorded too. One request middleware on the bot session sees every screen without touching handlers.
"""

from collections import OrderedDict
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog
from aiogram import BaseMiddleware
from aiogram.client.session.middlewares.base import BaseRequestMiddleware
from aiogram.methods import (
    EditMessageCaption,
    EditMessageMedia,
    EditMessageText,
    SendAnimation,
    SendDocument,
    SendMessage,
    SendPhoto,
    SendVideo,
)
from aiogram.types import ChatMemberUpdated, InlineKeyboardMarkup, Message, Update

from app.analytics.collector import SCREENS, Trace, mask, pattern, screen_of, trace, track
from app.config import settings


logger = structlog.get_logger(__name__)

_SCREEN_METHODS = (
    SendMessage,
    SendPhoto,
    SendVideo,
    SendAnimation,
    SendDocument,
    EditMessageText,
    EditMessageCaption,
    EditMessageMedia,
)
_REPEAT = timedelta(seconds=3)
_STALE = timedelta(days=1)
_SHOWN_CAP = 100_000

# shortcut: kept in memory, so the first press after a restart has no screen or dwell time;
# the report can still find that screen by msg_id in screen_viewed.
_shown: OrderedDict[tuple[int, int], tuple[str, datetime]] = OrderedDict()
_last_screen: dict[int, str] = {}
_last_press: dict[int, tuple[tuple[int, int], str, datetime, int]] = {}
_attempts: dict[tuple[int, str], int] = {}


def _remember(tg_id: int, msg_id: int, screen: str) -> None:
    key = (tg_id, msg_id)
    _shown[key] = (screen, datetime.now(UTC))
    _shown.move_to_end(key)
    if len(_shown) > _SHOWN_CAP:
        _shown.popitem(last=False)
    _last_screen[tg_id] = screen


def _button_id(button) -> str:
    if button.callback_data:
        return pattern(button.callback_data)
    if button.web_app:
        return 'web_app'
    if button.url:
        return 'url'
    if button.switch_inline_query is not None or button.switch_inline_query_chosen_chat:
        return 'share'
    return 'other'


def _buttons(markup) -> list[str]:
    if not isinstance(markup, InlineKeyboardMarkup):
        return []
    return [_button_id(button) for row in markup.inline_keyboard for button in row]


def _pressed(markup, data: str | None) -> tuple[str | None, str | None]:
    """Label and row.place of the pressed button, as the person saw it."""
    if not isinstance(markup, InlineKeyboardMarkup):
        return None, None
    for row_index, row in enumerate(markup.inline_keyboard, 1):
        for place, button in enumerate(row, 1):
            if button.callback_data == data:
                return button.text, f'{row_index}.{place}'
    return None, None


def _last_shown_at(message: Message) -> datetime:
    return datetime.fromtimestamp(message.edit_date, UTC) if message.edit_date else message.date


def _kind(message: Message) -> str:
    first = ((message.text or message.caption or '').strip().splitlines() or [''])[0]
    # shortcut: a push is named by its first line, so editing that line renames it; tag the sends if that hurts.
    return ''.join('#' if char.isdigit() else char for char in first)[:48] or 'media'


def _start_props(text: str) -> dict[str, str]:
    parts = text.split(maxsplit=1)
    param = parts[1].strip() if len(parts) > 1 else ''
    if not param:
        return {'source': 'organic'}
    # Gift and sign-in links carry secret tokens: only the kind of link is kept.
    if param.startswith('GIFT_'):
        return {'source': 'gift'}
    if param.startswith('webauth_'):
        return {'source': 'webauth'}
    return {'source': 'link', 'start_param': param[:64]}


def _begin(event: Update, data: dict[str, Any]) -> Trace | None:
    """What the person did and where they were. Read before any handler answers and moves them on."""
    if event.callback_query:
        callback = event.callback_query
        message = callback.message
        if not callback.from_user or not message or message.chat.type != 'private':
            return None
        trigger = pattern(callback.data or '')
        shown = _shown.get((message.chat.id, message.message_id))
        return Trace(
            tg_id=callback.from_user.id,
            via='button',
            screen=screen_of(trigger),
            where=shown[0] if shown else None,
            shown_at=shown[1] if shown else None,
            trigger=trigger,
        )
    message = event.message
    if not message or not message.from_user or message.chat.type != 'private':
        return None
    tg_id = message.from_user.id
    where = _last_screen.get(tg_id)
    text = message.text or ''
    if text.startswith('/'):
        command = text.split()[0].split('@')[0]
        return Trace(tg_id=tg_id, via='command', screen=SCREENS.get(command) or f'cmd_{command[1:]}', where=where)
    step = data.get('raw_state')
    if step:
        return Trace(tg_id=tg_id, via='input', screen=f'input:{step}', where=where)
    if message.text or message.photo:
        return Trace(tg_id=tg_id, via='text', screen='text', where=where)
    return Trace(tg_id=tg_id, via='message', screen='message', where=where)


async def _finish(event: Update, data: dict[str, Any], current: Trace) -> None:
    """Write what the person did, now that the handler has run (throttled? understood? step passed?)."""
    tg_id, step = current.tg_id, data.get('raw_state')
    base = {'update_id': event.update_id, 'at': current.at, 'throttled': current.throttled or None}

    if event.callback_query:
        callback = event.callback_query
        message = callback.message
        key = (message.chat.id, message.message_id)
        label, pos = _pressed(getattr(message, 'reply_markup', None), callback.data)
        previous = _last_press.get(tg_id)
        same = previous and previous[0] == key and previous[1] == current.trigger
        repeat = previous[3] + 1 if same and current.at - previous[2] <= _REPEAT else 0
        _last_press[tg_id] = (key, current.trigger, current.at, repeat)
        # Older messages come as InaccessibleMessage without a date: they are stale by definition.
        # aiogram gives date as a datetime but edit_date as unix seconds.
        stale = not isinstance(message, Message) or current.at - _last_shown_at(message) > _STALE
        dwell = int((current.at - current.shown_at).total_seconds() * 1000) if current.shown_at else None
        track(
            'button_clicked',
            tg_id,
            screen=current.where,
            **base,
            button=current.trigger,
            label=label,
            pos=pos,
            msg_id=message.message_id,
            dwell_ms=dwell,
            repeat=repeat,
            stale=stale,
            step=step,
        )
        return

    message = event.message
    if current.via == 'command':
        command = (message.text or '').split()[0].split('@')[0]
        if command == '/start':
            start = _start_props(message.text)
            track('bot_started', tg_id, screen=current.where, update_id=event.update_id, at=current.at, **start)
        else:
            track('command_sent', tg_id, screen=current.where, **base, command=command, step=step)
    elif current.via == 'input':
        state = data.get('state')
        ok = (await state.get_state() if state else None) != step
        attempt = _attempts.get((tg_id, step), 0) + 1
        if ok:
            _attempts.pop((tg_id, step), None)
        else:
            _attempts[(tg_id, step)] = attempt
        kind = 'text' if message.text else 'photo' if message.photo else 'other'
        track('input_submitted', tg_id, screen=current.where, **base, step=step, attempt=attempt, ok=ok, kind=kind)
    elif current.via == 'text' and message.photo:
        track('photo_sent', tg_id, screen=current.where, **base, intent=current.intent)
    elif current.via == 'text':
        understood = None if current.intent is None else current.intent != 'unknown'
        track(
            'text_sent',
            tg_id,
            screen=current.where,
            **base,
            intent=current.intent or 'other',
            understood=understood,
            text=mask(message.text),
        )


class AnalyticsUpdateMiddleware(BaseMiddleware):
    async def __call__(
        self,
        handler: Callable[[Update, dict[str, Any]], Awaitable[Any]],
        event: Update,
        data: dict[str, Any],
    ) -> Any:
        if not settings.ANALYTICS_ENABLED:
            return await handler(event, data)
        try:
            current = _begin(event, data)
        except Exception as error:
            logger.warning('Аналитика: не разобрали апдейт', error=error)
            current = None
        if current is None:
            return await handler(event, data)

        token = trace.set(current)
        try:
            return await handler(event, data)
        except Exception as error:
            kind = type(error).__name__
            track('error_shown', current.tg_id, screen=current.screen, update_id=event.update_id, kind=kind)
            raise
        finally:
            trace.reset(token)
            try:
                await _finish(event, data, current)
            except Exception as error:
                logger.warning('Аналитика: не записали действие', error=error)


class AnalyticsRequestMiddleware(BaseRequestMiddleware):
    """Every message the bot sends or edits in a private chat is a screen shown, or a push if nobody asked."""

    async def __call__(self, make_request, bot, method):
        # The chain returns the method's result itself (a Message), not a Response, whatever the type hint says.
        result = await make_request(bot, method)
        if settings.ANALYTICS_ENABLED and isinstance(method, _SCREEN_METHODS):
            try:
                _shown_screen(method, result)
            except Exception as error:
                logger.warning('Аналитика: не записали показ экрана', error=error)
        return result


def _shown_screen(method, message) -> None:
    if not isinstance(message, Message) or message.chat.type != 'private':
        return
    tg_id = message.chat.id
    buttons = _buttons(getattr(method, 'reply_markup', None))
    current = trace.get()
    if current and current.tg_id == tg_id:
        screen = 'throttled' if current.throttled else current.screen
        track('screen_viewed', tg_id, screen=screen, via=current.via, buttons=buttons, msg_id=message.message_id)
    else:
        kind = _kind(message)
        screen = f'push:{kind}'
        track('notification_sent', tg_id, screen=screen, kind=kind, buttons=buttons, msg_id=message.message_id)
    _remember(tg_id, message.message_id, screen)


async def track_block(event: ChatMemberUpdated, event_update: Update | None = None) -> None:
    """Telegram reports a private chat block or unblock only through my_chat_member."""
    if event.chat.type != 'private' or not event.from_user:
        return
    update_id = event_update.update_id if event_update else None
    status = event.new_chat_member.status
    if status == 'kicked':
        track('bot_blocked', event.from_user.id, update_id=update_id, last_screen=_last_screen.get(event.from_user.id))
    elif status == 'member':
        track('bot_unblocked', event.from_user.id, update_id=update_id)
