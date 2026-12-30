"""«Мешок», the New Year campaign: 28 December 2026 – 10 January 2027.

Everyone who pays gets one bag: 100 days of VPN for five friends. The owner throws it into any chat
as a card (inline mode, like the usual invite), the first five who have never paid pull out a random share.
Whoever connects brings the owner ten days.

- The friend's days are a free period (``is_trial``) on a real tariff, so nobody counts these people as paying
  and the usual free-period messages fit them. ``GiftBagShare.subscription_id`` tells them apart where it matters.
- The friend is invited by the owner as with an ordinary invite, the bonuses for the first payment stay.
- «Connected» is what the panel says: online after the share was taken. Its «first connection» event is no use,
  it does not come again for those who had tried the VPN before.
- All days go to the database together with ``panel_retry_since``: if the panel does not answer or the bot stops
  halfway, the monitoring loop sends them again.
- Those who paid once and left get no bag but ten days at once, on their old tariff (``send_gift``, ``take_gift``).
- An owner whose bag nobody touched for five days is reminded once, by a button in /meshok (``send_reminder``).
- The words are in gift_bag_texts.py, the pictures in assets/gift_bag (0.jpg is the empty bag, 5.jpg the full one).
"""

import asyncio
import html
import json
import secrets
import time
from collections import defaultdict
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import structlog
from aiogram import BaseMiddleware, Bot
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.types import (
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQueryResultCachedPhoto,
    InputMediaPhoto,
    InputSticker,
    SwitchInlineQueryChosenChat,
    TelegramObject,
)
from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.config import settings
from app.database.crud.notification import clear_notifications
from app.database.crud.server_squad import get_all_server_squads
from app.database.crud.subscription import (
    extend_subscription,
    generate_unique_short_id,
    restore_reserve_grace_if_active,
)
from app.database.crud.system_setting import get_setting_value, upsert_system_setting
from app.database.crud.tariff import get_all_tariffs, get_tariff_by_id
from app.database.crud.user import get_user_by_id, get_user_by_telegram_id
from app.database.database import AsyncSessionLocal
from app.database.models import (
    GiftBag,
    GiftBagCard,
    GiftBagShare,
    Subscription,
    SubscriptionEvent,
    SubscriptionStatus,
    Tariff,
    User,
    UserStatus,
)
from app.keyboards.icons import STYLE_PAY
from app.localization.texts import get_texts
from app.services import gift_bag_texts as words
from app.services.admin_notification_service import AdminNotificationService, NotificationCategory
from app.services.subscription_service import SubscriptionService
from app.utils.cache import cache
from app.utils.formatters import format_human_date, format_time_left
from app.utils.timezone import format_local_datetime, is_quiet_hours


logger = structlog.get_logger(__name__)

SHARES = (30, 25, 20, 15, 10)
REWARD_DAYS = 10
UNTIL = datetime(2027, 1, 10, 21, tzinfo=UTC)  # midnight in Moscow, 10 January is the last day
REMIND_AFTER = timedelta(days=1)
HURRY_FROM = UNTIL - timedelta(days=3)  # the last three days are named on the card

START_PREFIX = 'meshok_'
CALLBACK_PREFIX = 'meshok:'
GIFT_CALLBACK = 'gift_back'
# Kept in subscription_events: a payment clears sent_notifications, and the gift and the reminder come once.
GIFT_SENT, GIFT_TAKEN, BAG_REMINDED = 'gift_back_sent', 'gift_back_taken', 'gift_bag_reminded'
FULL_AFTER = timedelta(days=5)  # a bag nobody has touched for so long is worth a reminder
GONE_AFTER = timedelta(days=3)  # until then the reserve access works and the usual reminders come
INLINE_QUERY = 'нажмите на мешок выше'  # stands in the input field under the picture, so it says what to do

_PICTURES = Path(__file__).resolve().parents[2] / 'assets' / 'gift_bag'
_PHOTOS_KEY = 'GIFT_BAG_PHOTOS'
_PHOTOS = ('0', '1', '2', '3', '4', '5', 'banner')  # the bag by shares left, and the banner of the mailing
_EMOJI = {'bag': '🎒', 'mandarin': '🍊'}  # our own emoji → the usual one, seen where ours is not drawn
_LIVE = (SubscriptionStatus.ACTIVE.value, SubscriptionStatus.TRIAL.value, SubscriptionStatus.LIMITED.value)

_photo_ids: dict[str, str] = {}  # and the ids of our emoji
_panel_asked: dict[int, float] = {}  # share id → when the panel was last asked about it
_mailing: asyncio.Task | None = None


# ---------- pictures


async def load_photos(db: AsyncSession) -> dict[str, str]:
    """Telegram's ids of the pictures. A card in someone else's chat can only show an uploaded picture."""
    if not _photo_ids:
        _photo_ids.update(json.loads(await get_setting_value(db, _PHOTOS_KEY) or '{}'))
    return _photo_ids


async def upload_photos(bot: Bot, db: AsyncSession, chat_id: int, owner_id: int) -> None:
    """*owner_id*: whose emoji set it will be, Telegram makes no set without an owner."""
    messages = await bot.send_media_group(
        chat_id, [InputMediaPhoto(media=FSInputFile(_PICTURES / f'{name}.jpg')) for name in _PHOTOS]
    )
    ids = {name: message.photo[-1].file_id for name, message in zip(_PHOTOS, messages, strict=True)}
    ids |= await _make_emoji(bot, owner_id)
    _photo_ids.clear()
    _photo_ids.update(ids)
    await upsert_system_setting(db, _PHOTOS_KEY, json.dumps(_photo_ids), 'Картинки новогоднего мешка')
    await db.commit()


async def _make_emoji(bot: Bot, owner_id: int) -> dict[str, str]:
    """The ids of our own emoji. The set is made once; without it the mailing has the usual emoji."""
    name = f'ulya_meshok_by_{(await bot.me()).username}'
    try:
        try:
            emoji_set = await bot.get_sticker_set(name)
        except TelegramBadRequest:  # not made yet
            await bot.create_new_sticker_set(
                user_id=owner_id,
                name=name,
                title='Новый год с Ulya',
                stickers=[
                    InputSticker(sticker=FSInputFile(_PICTURES / f'{key}.png'), format='static', emoji_list=[emoji])
                    for key, emoji in _EMOJI.items()
                ],
                sticker_type='custom_emoji',
            )
            emoji_set = await bot.get_sticker_set(name)
    except TelegramAPIError as error:
        logger.error('The gift bag has no emoji of its own', error=error)
        return {}
    return {key: sticker.custom_emoji_id for key, sticker in zip(_EMOJI, emoji_set.stickers, strict=False)}


def has_photos() -> bool:
    """False also when the pictures were uploaded before the banner was added."""
    return all(name in _photo_ids for name in _PHOTOS)


def has_emoji() -> bool:
    return all(key in _photo_ids for key in _EMOJI)


def _photo(name: int | str) -> str | FSInputFile:
    return _photo_ids.get(str(name)) or FSInputFile(_PICTURES / f'{name}.jpg')


def _emoji(key: str) -> str:
    emoji_id = _photo_ids.get(key)
    return f'<tg-emoji emoji-id="{emoji_id}">{_EMOJI[key]}</tg-emoji>' if emoji_id else _EMOJI[key]


# ---------- the bag


def is_over() -> bool:
    return datetime.now(UTC) >= UNTIL


async def _taken(db: AsyncSession, bag_id: int) -> list[tuple[GiftBagShare, str | None]]:
    rows = await db.execute(
        select(GiftBagShare, User.first_name)
        .join(User, User.id == GiftBagShare.user_id)
        .where(GiftBagShare.bag_id == bag_id)
        .order_by(GiftBagShare.taken_at, GiftBagShare.id)
    )
    return [(share, name) for share, name in rows.all()]


def _left(taken: list[tuple[GiftBagShare, str | None]]) -> list[int]:
    gone = {share.days for share, _name in taken}
    return [days for days in SHARES if days not in gone]


async def _open_bag_of(db: AsyncSession, user_id: int) -> GiftBag | None:
    """The person's bag, if there is still something to throw."""
    if is_over():
        return None
    bag = await db.scalar(select(GiftBag).where(GiftBag.user_id == user_id, GiftBag.closed_at.is_(None)))
    return bag if bag and _left(await _taken(db, bag.id)) else None


async def has_open_bag(db: AsyncSession, user_id: int) -> bool:
    return await _open_bag_of(db, user_id) is not None


async def from_bag(db: AsyncSession, subscription_id: int) -> bool:
    """Whether this subscription is days pulled out of a bag. Once paid for, it is an ordinary one."""
    return bool(
        await db.scalar(
            select(GiftBagShare.id)
            .join(Subscription, Subscription.id == GiftBagShare.subscription_id)
            .where(GiftBagShare.subscription_id == subscription_id, Subscription.is_trial.is_(True))
        )
    )


def throw_button(text: str = words.THROW_BUTTON) -> InlineKeyboardButton:
    return InlineKeyboardButton(
        text=text,
        switch_inline_query_chosen_chat=SwitchInlineQueryChosenChat(
            query=INLINE_QUERY, allow_user_chats=True, allow_group_chats=True
        ),
        style=STYLE_PAY,
    )


def _keyboard(*buttons: InlineKeyboardButton) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[button] for button in buttons])


async def get_bag_tariff(db: AsyncSession) -> Tariff | None:
    """The tariff whose days are in the bag: the one from the settings or the cheapest monthly one."""
    if settings.GIFT_BAG_TARIFF_ID:
        return await get_tariff_by_id(db, settings.GIFT_BAG_TARIFF_ID)
    monthly = [
        tariff for tariff in await get_all_tariffs(db) if not tariff.is_daily and (tariff.period_prices or {}).get('30')
    ]
    return min(monthly, key=lambda tariff: tariff.period_prices['30'], default=None)


# ---------- the card in a chat


async def _draw(
    bot: Bot, db: AsyncSession, bag: GiftBag, card_id: str | None = None
) -> tuple[int, str, InlineKeyboardMarkup]:
    """How the bag looks now: the picture, the words, the button.

    One bag may go to several chats, so a card names only those who came by it.
    """
    taken = await _taken(db, bag.id)
    left = _left(taken)
    results = [
        (words.person(name) if card_id and share.card_id == card_id else None, share.days) for share, name in taken
    ]
    if left and not bag.closed_at and not is_over():
        pull = InlineKeyboardButton(
            text=words.PULL_BUTTON, callback_data=f'{CALLBACK_PREFIX}{bag.code}', style=STYLE_PAY
        )
        hurry = datetime.now(UTC) >= HURRY_FROM
        return len(left), words.card(results, left, hurry=hurry), _keyboard(pull)

    trial_days = await _trial_days(db)
    if left:
        text = words.card_closed(results, trial_days)
    else:
        thrown_at = await db.scalar(select(func.min(GiftBagCard.created_at)).where(GiftBagCard.bag_id == bag.id))
        last = taken[-1][0].taken_at
        text = words.card_empty(results, (last - (thrown_at or taken[0][0].taken_at)).total_seconds(), trial_days)
    owner_code = await db.scalar(select(User.referral_code).where(User.id == bag.user_id))
    link = settings.get_bot_referral_link(owner_code, (await bot.me()).username)
    return 0, text, _keyboard(InlineKeyboardButton(text=words.TRIAL_BUTTON, url=link, style=STYLE_PAY))


async def inline_card(bot: Bot, telegram_id: int) -> InlineQueryResultCachedPhoto | None:
    """What the owner sends into a chat."""
    async with AsyncSessionLocal() as db:
        user = await get_user_by_telegram_id(db, telegram_id)
        bag = await _open_bag_of(db, user.id) if user else None
        if not bag or not await load_photos(db):
            return None
        left, caption, markup = await _draw(bot, db, bag)
    return InlineQueryResultCachedPhoto(
        id=f'meshok_{left}',
        photo_file_id=_photo_ids[str(left)],
        title=words.INLINE_TITLE,
        caption=caption,
        parse_mode='HTML',
        reply_markup=markup,
    )


async def redraw(bot: Bot, bag_id: int) -> None:
    """Every known card of the bag as it is now. What did not work out is left for the next tick."""
    async with AsyncSessionLocal() as db:
        bag = await db.get(GiftBag, bag_id)
        if not bag:
            return
        bag.cards_stale = False  # before looking inside: a share pulled meanwhile marks the cards again
        await db.commit()
        if not await load_photos(db):
            return
        cards = (await db.scalars(select(GiftBagCard).where(GiftBagCard.bag_id == bag_id))).all()
        for card in cards:
            left, caption, markup = await _draw(bot, db, bag, card.inline_message_id)
            try:
                await bot.edit_message_media(
                    media=InputMediaPhoto(media=_photo(left), caption=caption, parse_mode='HTML'),
                    inline_message_id=card.inline_message_id,
                    reply_markup=markup,
                )
            except TelegramBadRequest as error:
                reason = str(error).lower()
                if 'message_id_invalid' in reason or 'message to edit not found' in reason:
                    await db.delete(card)  # the card was deleted from the chat
                elif 'not modified' not in reason:
                    logger.error('A gift bag card is not redrawn', bag_id=bag_id, error=error)
            except TelegramAPIError as error:
                logger.warning('A gift bag card will be redrawn later', bag_id=bag_id, error=error)
                bag.cards_stale = True
                break
        await db.commit()


async def _remember_card(db: AsyncSession, bag_id: int, inline_message_id: str) -> bool:
    """True for a card the bot has not seen yet."""
    if await db.get(GiftBagCard, inline_message_id):
        return False
    db.add(GiftBagCard(inline_message_id=inline_message_id, bag_id=bag_id))
    try:
        await db.commit()
    except IntegrityError:  # two people pressed at once
        await db.rollback()
        return False
    return True


class GiftBagCardMiddleware(BaseMiddleware):
    """Presses on the card in other people's chats, before the bot's own middlewares.

    Those answer a stranger with «start with /start» or ask to join the channel; here a stranger is the guest.
    """

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        if not isinstance(event, CallbackQuery) or not (event.data or '').startswith(CALLBACK_PREFIX):
            return await handler(event, data)
        try:
            await _press(event)
        except Exception as error:
            logger.error('A press on a gift bag failed', telegram_id=event.from_user.id, error=error)
            try:
                await event.answer(words.BROKEN, show_alert=True)
            except TelegramAPIError:
                pass
        return None


async def _press(callback: CallbackQuery) -> None:
    code = callback.data.removeprefix(CALLBACK_PREFIX)
    async with AsyncSessionLocal() as db:
        bag = await db.scalar(select(GiftBag).where(GiftBag.code == code))
        bag_id = bag.id if bag else None
        is_new = bool(
            bag and callback.inline_message_id and await _remember_card(db, bag_id, callback.inline_message_id)
        )
        user = await get_user_by_telegram_id(db, callback.from_user.id)
        refusal = await _refusal(db, code, None if user and user.status == UserStatus.DELETED.value else user)
    if refusal:
        await callback.answer(refusal, show_alert=True)
    else:
        # «Start» carries only the bag, and the names on the card depend on where the person came from.
        await cache.set(f'gift_bag_card:{callback.from_user.id}', callback.inline_message_id, expire=timedelta(days=14))
        username = (await callback.bot.me()).username
        await callback.answer(url=f'https://t.me/{username}?start={START_PREFIX}{code}')
    if is_new and bag_id:  # the card may have been thrown before the others pulled their days
        await redraw(callback.bot, bag_id)


# ---------- pulling a share


def _live(subscription: Subscription) -> bool:
    return subscription.status in _LIVE and bool(subscription.end_date) and subscription.end_date > datetime.now(UTC)


async def _refusal(db: AsyncSession, code: str, user: User | None) -> str | None:
    """Why this person gets nothing from this bag, or None. *user* is None for someone new to the bot."""
    bag = await db.scalar(select(GiftBag).where(GiftBag.code == code))
    if not bag or bag.closed_at or is_over():
        return words.CLOSED
    if user:
        if bag.user_id == user.id:
            return words.OWN_BAG
        if share := await db.scalar(select(GiftBagShare).where(GiftBagShare.user_id == user.id)):
            return words.pulled_before(share.days) if share.bag_id == bag.id else words.PULLED_ELSEWHERE
        if any(_live(sub) and not sub.is_trial for sub in user.subscriptions):
            return words.ALREADY_HAS_ULYA_AND_BAG if await has_open_bag(db, user.id) else words.ALREADY_HAS_ULYA
        if user.has_had_paid_subscription:
            return words.PAID_BEFORE
    if _left(await _taken(db, bag.id)):
        return None
    had_trial = bool(user and user.subscriptions)
    return words.empty(None if had_trial else await _trial_days(db))


async def _trial_days(db: AsyncSession) -> int | None:
    from app.handlers.referral import _free_trial_days

    return await _free_trial_days(db)


def is_payload(start_parameter: str | None) -> bool:
    return bool(start_parameter and start_parameter.startswith(START_PREFIX))


async def remember_guest(db: AsyncSession, telegram_id: int, start_parameter: str, *, known: bool) -> str | None:
    """Keeps which bag the person came for until they are registered; `open_for_guest` picks it up.

    Returns the owner's invite code for a new person: they are the owner's friend. None for a known one.
    """
    code = start_parameter.removeprefix(START_PREFIX)
    await cache.set(f'gift_bag:{telegram_id}', {'code': code, 'known': known}, expire=timedelta(days=14))
    if known:
        return None
    return await db.scalar(
        select(User.referral_code).join(GiftBag, GiftBag.user_id == User.id).where(GiftBag.code == code)
    )


async def open_for_guest(bot: Bot, user: User, *, with_consent: Callable[[str], str] | None = None) -> bool:
    """Gives the days to someone who came by the card. True when they got them and the welcome is not needed."""
    user_id, telegram_id = user.id, user.telegram_id
    pending = await cache.get(f'gift_bag:{telegram_id}')
    if not pending or not await cache.delete(f'gift_bag:{telegram_id}'):  # a second «Start» at the same moment
        return False
    try:
        card_id = await cache.get(f'gift_bag_card:{telegram_id}')
        refusal, bag_id, subscription_id = await _pull(user_id, pending['code'], pending['known'], card_id)
    except Exception as error:
        logger.error('The days from a gift bag were not given', user_id=user_id, error=error)
        await cache.set(f'gift_bag:{telegram_id}', pending, expire=timedelta(days=14))  # the next /start tries again
        await _tell(bot, telegram_id, words.BROKEN)
        return False
    if refusal:
        await _tell(bot, telegram_id, refusal)
        return False

    await _to_panel(subscription_id, guest=True)
    await _tell_guest(bot, telegram_id, subscription_id, with_consent)
    await redraw(bot, bag_id)
    await _tell_admins(bot, user_id)
    return True


async def _pull(
    user_id: int, code: str, was_known: bool, card_id: str | None
) -> tuple[str | None, int | None, int | None]:
    """(refusal, bag, subscription). The bag is locked, so two people cannot pull the same share."""
    async with AsyncSessionLocal() as db:
        bag = await db.scalar(select(GiftBag).where(GiftBag.code == code).with_for_update())
        user = await get_user_by_id(db, user_id)
        if refusal := await _refusal(db, code, user):
            return refusal, None, None
        tariff = await get_bag_tariff(db)
        if not tariff:
            raise RuntimeError('no tariff for the gift bag')

        now = datetime.now(UTC)
        days = secrets.choice(_left(await _taken(db, bag.id)))
        subscription = max(user.subscriptions, key=lambda sub: sub.end_date, default=None)
        starts = now
        if subscription is None:
            subscription = Subscription(
                user_id=user.id,
                remnawave_short_id=await generate_unique_short_id(db),
                autopay_days_before=settings.DEFAULT_AUTOPAY_DAYS_BEFORE,
            )
            db.add(subscription)
        else:  # a free period, over or still going: what is left of it stays
            restore_reserve_grace_if_active(subscription)
            if _live(subscription):
                starts = subscription.end_date
            await clear_notifications(db, subscription.id, commit=False)
        squads = list(tariff.allowed_squads or [])
        if not squads:  # an empty list means every server
            servers, _count = await get_all_server_squads(db, available_only=True)
            squads = [server.squad_uuid for server in servers if server.squad_uuid]
        subscription.status = SubscriptionStatus.ACTIVE.value
        subscription.is_trial = True
        subscription.autopay_enabled = False
        subscription.start_date = now
        subscription.end_date = starts + timedelta(days=days)
        subscription.tariff_id = tariff.id
        subscription.traffic_limit_gb = tariff.traffic_limit_gb
        subscription.traffic_used_gb = 0.0
        subscription.purchased_traffic_gb = 0
        subscription.device_limit = tariff.device_limit
        subscription.connected_squads = squads
        subscription.panel_retry_since = now
        await db.flush()
        db.add(
            GiftBagShare(
                bag_id=bag.id,
                user_id=user.id,
                subscription_id=subscription.id,
                days=days,
                card_id=card_id,
                was_known=was_known,
                taken_at=now,
            )
        )
        bag.cards_stale = True
        await db.commit()
        logger.info('A share is pulled out of a gift bag', bag_id=bag.id, user_id=user_id, days=days)
        return None, bag.id, subscription.id


async def _to_panel(subscription_id: int, *, guest: bool = False, on_reserve: bool = False) -> None:
    """The panel gets the new date. If it does not answer, the monitoring loop repeats (``panel_retry_since``)."""
    try:
        async with AsyncSessionLocal() as db:
            subscription = await db.scalar(
                select(Subscription)
                .options(selectinload(Subscription.user), selectinload(Subscription.tariff))
                .where(Subscription.id == subscription_id)
            )
            multi = settings.is_multi_tariff_enabled()
            in_panel = subscription.remnawave_uuid if multi else subscription.user.remnawave_uuid
            if in_panel and not guest:
                await SubscriptionService().update_remnawave_user(db, subscription, sync_squads=on_reserve)
            else:  # a guest may be in the panel, long gone from it or new: this one sorts it out
                await SubscriptionService().create_remnawave_user(
                    db, subscription, reset_traffic=guest, reset_reason='gift bag'
                )
    except Exception as error:
        logger.error('Gift bag: the panel will get it later', subscription_id=subscription_id, error=error)


# ---------- messages


async def _tell(bot: Bot, telegram_id: int, text: str, *buttons: InlineKeyboardButton, **kwargs: Any) -> bool:
    """A plain message. False when the person blocked the bot or Telegram did not take it."""
    try:
        await bot.send_message(telegram_id, text, reply_markup=_keyboard(*buttons) if buttons else None, **kwargs)
        return True
    except TelegramAPIError as error:
        logger.warning('A gift bag message was not delivered', telegram_id=telegram_id, error=error)
        return False


async def _show(bot: Bot, telegram_id: int, left: int, text: str, *buttons: InlineKeyboardButton) -> bool:
    """The same with the picture of the bag. Quiet at night."""
    try:
        await bot.send_photo(
            telegram_id,
            _photo(left),
            caption=text,
            reply_markup=_keyboard(*buttons) if buttons else None,
            disable_notification=is_quiet_hours(),
        )
        return True
    except TelegramAPIError as error:
        logger.warning('A gift bag message was not delivered', telegram_id=telegram_id, error=error)
        return False


async def _tell_guest(
    bot: Bot, telegram_id: int, subscription_id: int, with_consent: Callable[[str], str] | None
) -> None:
    from app.keyboards.main_menu import connect_button

    async with AsyncSessionLocal() as db:
        await load_photos(db)
        subscription = await db.scalar(
            select(Subscription).options(selectinload(Subscription.user)).where(Subscription.id == subscription_id)
        )
        days = await db.scalar(select(GiftBagShare.days).where(GiftBagShare.subscription_id == subscription_id))
        day_and_month = format_human_date(subscription.end_date, 'ru').split()[:2]  # a month ahead, the year is clear
        text = words.friend_got(days, '\u00a0'.join(day_and_month), subscription.traffic_limit_gb)
        button = connect_button(
            get_texts(subscription.user.language),
            subscription,
            sub_suffix=f':{subscription.id}' if settings.is_multi_tariff_enabled() else '',
        )
    await _show(bot, telegram_id, 5, with_consent(text) if with_consent else text, button)


async def send_ending(bot: Bot, db: AsyncSession, user: User, subscription: Subscription) -> Any:
    """Instead of «Бесплатная подписка закончится»: the same tariff costs so much."""
    from app.handlers.subscription.tariff_purchase import tariff_list_price

    price = tariff_list_price(subscription.tariff, user) if subscription.tariff else None
    monthly = bool(price and price[1] == 30)
    price_text = f'{settings.format_price(price[0])} в месяц'.replace(' ₽', '\u00a0₽') if monthly else None
    await load_photos(db)
    return await bot.send_photo(
        user.telegram_id,
        _photo(0),
        caption=words.friend_ending(format_time_left(subscription.end_date, 'ru'), price_text),
        reply_markup=_keyboard(
            InlineKeyboardButton(
                text=words.KEEP_BUTTON,
                callback_data=f'tariff_select:{subscription.tariff_id}' if price_text else 'menu_buy',
                style=STYLE_PAY,
            )
        ),
    )


# ---------- every two minutes (monitoring_service)


async def tick(bot: Bot) -> None:
    async with AsyncSessionLocal() as db:
        if not await db.scalar(select(GiftBag.id).limit(1)):
            return
        if is_over():
            await db.execute(
                update(GiftBag).where(GiftBag.closed_at.is_(None)).values(closed_at=func.now(), cards_stale=True)
            )
            await db.commit()
        waiting = (
            await db.execute(
                select(GiftBagShare, Subscription, User)
                .join(Subscription, Subscription.id == GiftBagShare.subscription_id)
                .join(User, User.id == GiftBagShare.user_id)
                .where(GiftBagShare.connected_at.is_(None), Subscription.end_date > func.now())
            )
        ).all()
        stale = (await db.scalars(select(GiftBag.id).where(GiftBag.cards_stale.is_(True)).limit(20))).all()

    connected, idle = [], defaultdict(list)
    for share, subscription, user in waiting:
        if not _time_to_ask(share):
            continue
        online = await _is_connected(share, subscription, user)
        if online:
            connected.append(share)
        elif online is False and not share.reminded_at and datetime.now(UTC) - share.taken_at >= REMIND_AFTER:
            idle[share.bag_id].append((share.id, words.person(user.first_name)))

    rewarded = [(share.user_id, bag_id) for share in connected if (bag_id := await _reward(share.id))]
    told = {bag_id: await _tell_connected(bot, bag_id) for bag_id in dict.fromkeys(bag_id for _id, bag_id in rewarded)}
    for guest_id, bag_id in rewarded:
        await _tell_admins(bot, guest_id, connected=True, owner_told=told[bag_id])
    if not is_quiet_hours():
        for bag_id, shares in idle.items():
            await _tell_not_connected(bot, bag_id, shares)
    for bag_id in stale:
        await redraw(bot, bag_id)
        await asyncio.sleep(0.2)


def _time_to_ask(share: GiftBagShare) -> bool:
    """The fresh ones every tick, later every ten minutes, after two days once an hour."""
    age = datetime.now(UTC) - share.taken_at
    every = 0 if age < timedelta(hours=2) else 600 if age < timedelta(days=2) else 3600
    if time.monotonic() - _panel_asked.get(share.id, -every) < every:
        return False
    _panel_asked[share.id] = time.monotonic()
    return True


async def _is_connected(share: GiftBagShare, subscription: Subscription, user: User) -> bool | None:
    """Whether the friend has been online since pulling the share. None when the panel did not say."""
    uuid = subscription.remnawave_uuid if settings.is_multi_tariff_enabled() else user.remnawave_uuid
    if not uuid:
        return False
    try:
        async with SubscriptionService().get_api_client() as api:
            panel_user = await api.get_user_by_uuid(uuid)
    except Exception as error:
        logger.debug('Gift bag: the panel did not answer', user_id=user.id, error=error)
        return None
    if panel_user is None:
        return None
    seen = panel_user.online_at or panel_user.first_connected_at
    return bool(seen and seen > share.taken_at)


async def _reward(share_id: int) -> int | None:
    """Ten days to the owner, once per share. Returns the bag."""
    async with AsyncSessionLocal() as db:
        share = await db.get(GiftBagShare, share_id, with_for_update=True)
        if not share or share.connected_at:
            return None
        now = datetime.now(UTC)
        bag = await db.get(GiftBag, share.bag_id)
        owner = await get_user_by_id(db, bag.user_id)
        share.connected_at = now
        on_reserve, subscription = False, _owner_subscription(owner)
        if subscription:
            await db.refresh(subscription, ['status', 'end_date'], with_for_update=True)
            if _live(subscription):
                # Days only: extending the usual way may also reset the gigabytes.
                subscription.end_date += timedelta(days=REWARD_DAYS)
                await clear_notifications(db, subscription.id, commit=False)
            else:
                on_reserve = restore_reserve_grace_if_active(subscription)
                await extend_subscription(db, subscription, REWARD_DAYS, commit=False)
            subscription.panel_retry_since = now
        else:
            logger.warning('Gift bag: the owner has no subscription to add the days to', user_id=owner.id)
        await db.commit()
        bag_id, subscription_id = bag.id, subscription.id if subscription else None
    if subscription_id:
        await _to_panel(subscription_id, on_reserve=on_reserve)
    return bag_id


def _owner_subscription(owner: User) -> Subscription | None:
    """The paid subscription that gets the days: a live one first, then the one that ended last."""
    paid = [sub for sub in owner.subscriptions if not sub.is_trial and not (sub.tariff and sub.tariff.is_daily)]
    return max(paid, key=lambda sub: (_live(sub), sub.end_date), default=None)


def has_paid_subscription(user: User) -> bool:
    return _owner_subscription(user) is not None


async def _tell_connected(bot: Bot, bag_id: int) -> bool:
    async with AsyncSessionLocal() as db:
        await load_photos(db)
        bag = await db.get(GiftBag, bag_id)
        owner = await get_user_by_id(db, bag.user_id)
        taken = await _taken(db, bag_id)
        left = _left(taken)
        is_open = not bag.closed_at and not is_over()
        text = words.owner_connected(sum(1 for share, _name in taken if share.connected_at), not left)
    buttons = [throw_button(words.THROW_MORE_BUTTON)] if left and is_open else []
    return await _show(bot, owner.telegram_id, len(left), text, *buttons)


async def _tell_admins(bot: Bot, guest_id: int, *, connected: bool = False, owner_told: bool = True) -> None:
    """Who pulled what and who connected, for the admins' chat. A failure here never stops the campaign."""
    service = AdminNotificationService(bot)
    if not service.is_enabled:
        return
    try:
        async with AsyncSessionLocal() as db:
            share = await db.scalar(select(GiftBagShare).where(GiftBagShare.user_id == guest_id))
            guest = await get_user_by_id(db, guest_id)
            owner = await get_user_by_id(db, (await db.get(GiftBag, share.bag_id)).user_id)
            taken, numbers = await _taken(db, share.bag_id), await stats(db)
            common = {
                'friend': words.admin_person(guest.first_name, guest.username, guest.telegram_id),
                'owner': words.admin_person(owner.first_name, owner.username, owner.telegram_id),
                'days': share.days,
                'pulled': numbers['pulled'],
                'connected': numbers['connected'],
            }
            if connected:
                paid = _owner_subscription(owner)
                text = words.admin_connected(
                    **common,
                    taken_at=format_local_datetime(share.taken_at, '%d.%m.%Y %H:%M'),
                    owner_until=format_local_datetime(paid.end_date, '%d.%m.%Y') if paid else None,
                    was_told=owner_told,
                    from_bag=sum(1 for one, _name in taken if one.connected_at),
                )
            else:
                subscription = await db.get(Subscription, share.subscription_id)
                tariff = await get_tariff_by_id(db, subscription.tariff_id)
                gigabytes = f'{subscription.traffic_limit_gb} ГБ' if subscription.traffic_limit_gb else 'безлимит'
                text = words.admin_pulled(
                    **common,
                    was_known=share.was_known,
                    until=format_local_datetime(subscription.end_date, '%d.%m.%Y'),
                    tariff=f'{html.escape(tariff.name)}, устройств: {subscription.device_limit}, {gigabytes}',
                    left=_left(taken),
                )
        await service.send_admin_notification(text, category=NotificationCategory.TRIALS, silent=True)
    except Exception as error:
        logger.error('Gift bag: the admins were not told', user_id=guest_id, error=error)


async def _tell_not_connected(bot: Bot, bag_id: int, shares: list[tuple[int, str]]) -> None:
    async with AsyncSessionLocal() as db:
        await load_photos(db)
        await db.execute(
            update(GiftBagShare)
            .where(GiftBagShare.id.in_([share_id for share_id, _name in shares]))
            .values(reminded_at=func.now())
        )
        await db.commit()
        telegram_id = await db.scalar(
            select(User.telegram_id).join(GiftBag, GiftBag.user_id == User.id).where(GiftBag.id == bag_id)
        )
        left = len(_left(await _taken(db, bag_id)))
    await _show(bot, telegram_id, left, words.owner_not_connected([name for _id, name in shares]))


# ---------- launch (handlers/admin/gift_bag.py)


def _payers():
    """Those who pay now and have not been told about the bag yet."""
    return (
        select(User.id)
        .join(Subscription, Subscription.user_id == User.id)
        .outerjoin(GiftBag, GiftBag.user_id == User.id)
        .where(
            User.status == UserStatus.ACTIVE.value,
            User.telegram_id.is_not(None),
            User.has_had_paid_subscription.is_(True),
            Subscription.is_trial.is_(False),
            Subscription.status.in_(_LIVE),
            Subscription.end_date > func.now(),
            or_(GiftBag.id.is_(None), GiftBag.sent_at.is_(None)),
        )
        .distinct()
    )


def _gone():
    """Those who paid once, have had no subscription for three days and have not been told about the gift yet."""
    told = select(SubscriptionEvent.id).where(
        SubscriptionEvent.user_id == User.id, SubscriptionEvent.event_type == GIFT_SENT
    )
    return select(User.id).where(
        User.status == UserStatus.ACTIVE.value,
        User.telegram_id.is_not(None),
        User.has_had_paid_subscription.is_(True),
        User.subscriptions.any(Subscription.is_trial.is_(False)),
        ~User.subscriptions.any(Subscription.end_date > datetime.now(UTC) - GONE_AFTER),
        ~told.exists(),
    )


def _full():
    """Those who pay and whose bag nobody has touched for five days, if they were not reminded yet.

    A card is known only since the first press on it: a bag thrown into a silent chat is here too.
    """
    told = select(SubscriptionEvent.id).where(
        SubscriptionEvent.user_id == User.id, SubscriptionEvent.event_type == BAG_REMINDED
    )
    return (
        select(User.id)
        .join(GiftBag, GiftBag.user_id == User.id)
        .where(
            User.status == UserStatus.ACTIVE.value,
            User.telegram_id.is_not(None),
            User.subscriptions.any(
                and_(
                    Subscription.is_trial.is_(False),
                    Subscription.status.in_(_LIVE),
                    Subscription.end_date > func.now(),
                )
            ),
            GiftBag.sent_at < datetime.now(UTC) - FULL_AFTER,
            GiftBag.closed_at.is_(None),
            ~select(GiftBagCard.bag_id).where(GiftBagCard.bag_id == GiftBag.id).exists(),
            ~select(GiftBagShare.id).where(GiftBagShare.bag_id == GiftBag.id).exists(),
            ~told.exists(),
        )
    )


async def stats(db: AsyncSession) -> dict[str, int]:
    async def count(query) -> int:
        return await db.scalar(select(func.count()).select_from(query.subquery())) or 0

    return {
        'to_send': await count(_payers()),
        'sent': await count(select(GiftBag.id).where(GiftBag.sent_at.is_not(None))),
        'thrown': await count(select(GiftBagCard.bag_id).distinct()),
        'pulled': await count(select(GiftBagShare.id)),
        'pulled_new': await count(select(GiftBagShare.id).where(GiftBagShare.was_known.is_(False))),
        'connected': await count(select(GiftBagShare.id).where(GiftBagShare.connected_at.is_not(None))),
        'full': await count(_full()),
        'reminded': await count(select(SubscriptionEvent.id).where(SubscriptionEvent.event_type == BAG_REMINDED)),
        'gone': await count(_gone()),
        'gift_sent': await count(select(SubscriptionEvent.id).where(SubscriptionEvent.event_type == GIFT_SENT)),
        'gift_taken': await count(select(SubscriptionEvent.id).where(SubscriptionEvent.event_type == GIFT_TAKEN)),
    }


async def send_bag(bot: Bot, user_id: int) -> bool:
    """Gives the person their bag, if they have none, and tells them about it.

    Raises ``TelegramRetryAfter`` for the caller to wait. Someone who blocked the bot counts as told.
    """
    async with AsyncSessionLocal() as db:
        await load_photos(db)
        telegram_id = await db.scalar(select(User.telegram_id).where(User.id == user_id))
        bag = await db.scalar(select(GiftBag).where(GiftBag.user_id == user_id))
        if not bag:
            bag = GiftBag(user_id=user_id, code=secrets.token_urlsafe(6))
            db.add(bag)
            await db.commit()
        delivered = True
        try:
            await bot.send_photo(
                telegram_id,
                _photo('banner'),
                caption=words.owner_intro(_emoji('bag'), _emoji('mandarin')),
                reply_markup=_keyboard(throw_button()),
            )
        except (TelegramForbiddenError, TelegramBadRequest) as error:
            if isinstance(error, TelegramBadRequest) and 'chat not found' not in str(error).lower():
                raise  # our mistake, not a lost person: they must stay in the list
            logger.info('The gift bag did not reach its owner', user_id=user_id, error=error)
            delivered = False
        bag.sent_at = datetime.now(UTC)
        await db.commit()
        return delivered


async def show_reminder(bot: Bot, chat_id: int) -> None:
    await bot.send_photo(
        chat_id,
        _photo(5),
        caption=words.owner_reminder(_emoji('bag'), _emoji('mandarin')),
        reply_markup=_keyboard(throw_button()),
    )


async def send_reminder(bot: Bot, user_id: int) -> bool:
    """Tells the owner once more that the bag is still full. Raises like ``send_bag``."""
    async with AsyncSessionLocal() as db:
        await load_photos(db)
        telegram_id = await db.scalar(select(User.telegram_id).where(User.id == user_id))
        delivered = True
        try:
            await show_reminder(bot, telegram_id)
        except (TelegramForbiddenError, TelegramBadRequest) as error:
            if isinstance(error, TelegramBadRequest) and 'chat not found' not in str(error).lower():
                raise
            logger.info('The reminder did not reach the owner of the bag', user_id=user_id, error=error)
            delivered = False
        db.add(SubscriptionEvent(user_id=user_id, event_type=BAG_REMINDED))
        await db.commit()
        return delivered


async def show_gift(bot: Bot, chat_id: int) -> None:
    await bot.send_photo(
        chat_id,
        FSInputFile(_PICTURES / 'gift.jpg'),
        caption=words.gift_intro(_emoji('bag'), _emoji('mandarin')),
        reply_markup=_keyboard(
            InlineKeyboardButton(text=words.GIFT_BUTTON, callback_data=GIFT_CALLBACK, style=STYLE_PAY)
        ),
    )


async def send_gift(bot: Bot, user_id: int) -> bool:
    """Tells someone who left about the ten days. Raises like ``send_bag``."""
    async with AsyncSessionLocal() as db:
        await load_photos(db)
        telegram_id = await db.scalar(select(User.telegram_id).where(User.id == user_id))
        delivered = True
        try:
            await show_gift(bot, telegram_id)
        except (TelegramForbiddenError, TelegramBadRequest) as error:
            if isinstance(error, TelegramBadRequest) and 'chat not found' not in str(error).lower():
                raise
            logger.info('The gift did not reach the person', user_id=user_id, error=error)
            delivered = False
        db.add(SubscriptionEvent(user_id=user_id, event_type=GIFT_SENT))
        await db.commit()
        return delivered


def gift_refusal(user: User) -> str | None:
    """Why this person cannot take the gift, whether or not it was sent to them."""
    if any(_live(sub) for sub in user.subscriptions):
        return words.GIFT_HAS_ULYA
    return None if has_paid_subscription(user) else words.GIFT_NEVER_PAID


async def take_gift(bot: Bot, user_id: int) -> str | None:
    """Ten days on the tariff the person had. Returns the words of a refusal, or None when the days are given."""
    async with AsyncSessionLocal() as db:
        user = await get_user_by_id(db, user_id)
        subscription = _owner_subscription(user)
        if subscription:  # two presses at once: the second waits here and finds the gift taken
            await db.refresh(subscription, ['status', 'end_date'], with_for_update=True)
        events = set(
            await db.scalars(
                select(SubscriptionEvent.event_type).where(
                    SubscriptionEvent.user_id == user_id, SubscriptionEvent.event_type.in_([GIFT_SENT, GIFT_TAKEN])
                )
            )
        )
        if GIFT_TAKEN in events:
            return words.GIFT_TAKEN
        if GIFT_SENT not in events:  # an admin pressed the sample above «Да, разослать»
            return words.GIFT_SAMPLE
        if refusal := gift_refusal(user):
            return refusal
        if is_over():
            return words.GIFT_OVER

        old_link = subscription.subscription_url
        restore_reserve_grace_if_active(subscription)
        if subscription.status == SubscriptionStatus.LIMITED.value:
            # extend_subscription leaves a limited one limited, and here the gigabytes start anew.
            subscription.status = SubscriptionStatus.EXPIRED.value
        await extend_subscription(
            db,
            subscription,
            REWARD_DAYS,
            traffic_limit_gb=subscription.tariff.traffic_limit_gb if subscription.tariff else None,
            commit=False,
        )
        subscription.traffic_used_gb = 0.0
        subscription.autopay_enabled = False  # «деньги не спишутся»
        subscription.panel_retry_since = datetime.now(UTC)
        db.add(SubscriptionEvent(user_id=user_id, subscription_id=subscription.id, event_type=GIFT_TAKEN))
        await db.commit()
        subscription_id = subscription.id
    logger.info('The gift for coming back is taken', user_id=user_id, subscription_id=subscription_id)
    await _to_panel(subscription_id, guest=True)
    await _tell_gift_on(bot, subscription_id, old_link)
    return None


async def _tell_gift_on(bot: Bot, subscription_id: int, old_link: str | None) -> None:
    from app.keyboards.main_menu import connect_button

    async with AsyncSessionLocal() as db:
        subscription = await db.scalar(
            select(Subscription)
            .options(selectinload(Subscription.user), selectinload(Subscription.tariff))
            .where(Subscription.id == subscription_id)
        )
        user, numbers = subscription.user, await stats(db)
        day_and_month = format_human_date(subscription.end_date, 'ru').split()[:2]
        text = words.gift_on(
            '\u00a0'.join(day_and_month),
            subscription.traffic_limit_gb,
            same_link=bool(old_link) and subscription.subscription_url == old_link,
        )
        button = connect_button(
            get_texts(user.language),
            subscription,
            sub_suffix=f':{subscription.id}' if settings.is_multi_tariff_enabled() else '',
        )
        gigabytes = f'{subscription.traffic_limit_gb} ГБ' if subscription.traffic_limit_gb else 'безлимит'
        name = html.escape(subscription.tariff.name) if subscription.tariff else 'без тарифа'
        for_admins = words.admin_gift(
            person=words.admin_person(user.first_name, user.username, user.telegram_id),
            tariff=f'{name}, устройств: {subscription.device_limit}, {gigabytes}',
            until=format_local_datetime(subscription.end_date, '%d.%m.%Y'),
            sent=numbers['gift_sent'],
            taken=numbers['gift_taken'],
        )
    await _tell(bot, user.telegram_id, text, button)
    service = AdminNotificationService(bot)
    if service.is_enabled:
        try:
            await service.send_admin_notification(for_admins, category=NotificationCategory.TRIALS, silent=True)
        except Exception as error:
            logger.error('Gift bag: the admins were not told', user_id=user.id, error=error)


# kind → whom to send to, what to send, what to report
_MAILINGS = {
    'bag': (_payers, send_bag, '🎒 Мешки разосланы'),
    'gift': (_gone, send_gift, '🎁 Подарки разосланы'),
    'remind': (_full, send_reminder, '🎅 Напоминания разосланы'),
}


def is_mailing() -> bool:
    return _mailing is not None and not _mailing.done()


def start_mailing(bot: Bot, admin_id: int, kind: str) -> bool:
    global _mailing
    if is_mailing() or is_over():
        return False
    _mailing = asyncio.create_task(_mail(bot, admin_id, kind))
    return True


async def _mail(bot: Bot, admin_id: int, kind: str) -> None:
    """Stopped halfway, a mailing goes on from the same place when started again."""
    whom, send, done = _MAILINGS[kind]
    async with AsyncSessionLocal() as db:
        user_ids = (await db.scalars(whom())).all()
    delivered = failed = 0
    for user_id in user_ids:
        for _attempt in range(3):
            try:
                if await send(bot, user_id):
                    delivered += 1
                else:
                    failed += 1
                break
            except TelegramRetryAfter as error:
                await asyncio.sleep(error.retry_after + 1)
            except Exception as error:
                logger.error('The gift bag was not sent', user_id=user_id, kind=kind, error=error)
                failed += 1
                break
        await asyncio.sleep(0.06)  # Telegram takes about thirty messages a second
    logger.info('The gift bags are sent', kind=kind, delivered=delivered, failed=failed)
    await _tell(bot, admin_id, f'{done}: {delivered}. Не дошло: {failed}.')
