"""Answers to words typed instead of pressing buttons: «продлить», «не работает», «поддержка».

Outside any input step the bot used to answer every message with «Не понимаю эту
команду». Now it finds the topic by word stems, common typos included, looks at the
person's subscription and answers with the facts and a button to the screen that
solves it. The topics and the words come from the first messages people wrote to
support. A long message describes a problem: the answer offers to pass it to support
as it is, so nobody retypes it in the question form. A screenshot gets the same offer,
its caption read as text.
"""

import re
from datetime import UTC, datetime, timedelta

import structlog
from aiogram import types
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy.ext.asyncio import AsyncSession

from app.analytics.collector import note_intent
from app.config import settings
from app.database.crud.ticket import TicketCRUD, TicketMessageCRUD
from app.database.models import TicketStatus, User
from app.handlers.menu import _get_subscription_status, _monthly_price_from, _trial_days_if_available, build_main_menu
from app.handlers.support import support_screen
from app.handlers.tickets import notify_admins_about_new_ticket, notify_admins_about_ticket_reply
from app.keyboards.icons import STYLE_PAY, icon_button
from app.keyboards.inline import get_back_keyboard
from app.keyboards.main_menu import (
    _direct_support_url,
    _is_support_enabled,
    _loaded_tariff,
    _support_button,
    build_main_menu_keyboard,
    connect_button,
    ios_happ_guide_button,
    is_trial_available,
    keep_single_accent,
    write_support_button,
)
from app.localization.texts import get_rules, get_texts
from app.services.support_settings_service import SupportSettingsService
from app.utils.cache import RateLimitCache
from app.utils.formatters import format_days_declension


logger = structlog.get_logger(__name__)

# From this many words (greeting left out) a message describes a situation, not a topic.
LONG_MESSAGE_WORDS = 8
# The question form caps text at 500 for photo captions; plain text is paged in both ticket views.
TICKET_TEXT_LIMIT = 2000
SEND_CALLBACK = 'text_to_ticket'
# A question answered this long ago is done: a new message starts a new one instead of reopening it.
STALE_ANSWER_DAYS = 3

_GREETING = re.compile(
    r'^(?:(?:здравств\w*|здраств\w*|здраст\w*|здрасьте|привет\w*|приветств\w*|ку|хай|хеллоу|hello|hi|hey'
    r'|добр\w* (?:день|дня|утро|утра|вечер|вечера|ночи|ночь)|доброго времени суток)(?: |$))+'
)
_NOT = r'\bне ?'
_PROBLEM = (
    _NOT + r'(?:работа|раб\b|робит|пашет|заработ|подключа|коннект|груз|загруж|прогруж|открыва|заход|включа|'
    r'запуска|ловит|соединя|видит|показыва|отвеча|пуска|удаля)'
    r'|\bнераб|\bперестал|\bслома|\bотключил|\bотключа|\bвыключа|\bвырубил|\bош\w?бк|\bтормоз|\bмедлен|\bскорост'
    r'|\bпинг\b|\bлаг[аи]|\bвисн|\bзавис(?:\b|а|л|н)|\bпроседа|\bпропал|\bслетел|\bвылета|\bтайм ?аут|\bофф?лайн|\bглюч|\bупал'
    r'|\bлежит|\bпроблем|\bплох|\bхуже|\bдолго (?:\w+ )?груз|\bбаг|\bдел(?:ся|ась|ись)\b|\bистек|\bбел\w* экран|\bпишет\b'
    r'|\bнет сервер|\bна улице\b|\bвне дома'
    r'|\bкогда (?:\w+ ){0,2}(?:заработа|почин|восстанов)'
    r'|\bnot work|\bdoesn ?t work|\bisn ?t work|\bbroken|\berror|\btimeout|\bslow'
)
_THANKS = r'\bсп(?:а|о)?сиб|\bспс\b|\bпасиб|\bблагодар|\bсенк|\bthank|\bthx'
_IOS = re.compile(r'\bайфон|\biphone|\bios\b|\bайос|\bapple|\bэпл|\bapp ?store|\bапп? ?стор|\bаппстор|\bipad|\bайпад')
_CONNECT_VERB = r'подключ|добав|настро|установ|скача'
# A name to greet by: two letters or more, «Анна-Мария» whole. Only letters, so it is safe in HTML.
_NAME = re.compile(r'[^\W\d_]{2,}(?:-[^\W\d_]+)*')

# Order matters: the first topic found wins. The flag marks topics that only make sense
# as a short message; a long one with such a word is offered to support instead.
_INTENTS = [
    (
        'refund',
        r'\bвозврат|\bверн\w* (?:\w+ )?(?:деньг|денег|средств|оплат)|\bотмен\w* (?:\w+ )?подписк|\bотписа'
        r'|\brefund|\bmoney back',
        False,
    ),
    (
        'payment',
        r'\bоплатил|\bоплачен|\bзаплатил|\bкупил|\bпр[ао]длил|\bпер[еи]в[её]л|\bзакинул|\bположил|\bпополнил'
        r'|\bдень?г|\bденег|\bсписа|\bчек\b|\bоплат[аеуы]\b|\bpaid\b|\bpayment',
        False,
    ),
    ('problem', _PROBLEM, False),
    # «Спасибо, получилось»: thanks that close the matter, even with «приложение» or «подключил» in them.
    ('thanks', r'(?=.*(?:' + _THANKS + r'))(?=.*\b(?:получил|заработал|работает|разобрал|нормализ|починил))', False),
    (
        'support',
        r'\b(?:тех ?)?по[дт]?д?[еи]рж(?!ива)|\bсап+орт|\bсуп+орт|\bsupport|\bадмин|\bменеджер'
        r'|\bживо\w* (?:человек|оператор)',
        True,
    ),
    ('renew', r'\bпр[ао]дл(?!ил)|\bпродолж\w* подписк|\bоплатить|\bоплачу|\brenew|\bextend', False),
    ('trial', r'\bпробн|\bбесплатн|\bтестов|\bтриал|\btrial|\bпопробова|\bfree\b', False),
    ('devices', r'^(?!.*(?:' + _CONNECT_VERB + r')).*\b(?:устройств|девайс|device|подели)', False),
    (
        'tariff',
        r'\bтариф|\bгига|\bгиг\b|\bгигов|\bгб\b|\d ?гб\b|\bgb\b|\bтраф+ик|\bлимит|\bбезлимит|\bсемейн'
        r'|\bмобильн\w* интернет|\bplan\b|\btraffic',
        False,
    ),
    (
        'price',
        r'\bстоит\b|\bстоимост|\bцен[аеуы]\b|\bпочем\b|\bпрайс|\bкупить|\bкуплю|\bпокупк|\bоформ|\bприобр'
        r'|\bprice|\bcost|\bhow much|\bbuy\b',
        False,
    ),
    (
        'connect',
        r'\b(?:' + _CONNECT_VERB + r')|\bвстав|\bприложени|\bключ\w?\b|\bссылк|\bконфиг|\bhapp|\bхап+|\bv2ray|\bhiddify'
        r'|\bstreisand|\bv2box|\bnekobox|\bkaring|\bandroid|\bандро|\bкомп(?:ьютер|\b|а\b|е\b)|\bпк\b|\bноут|\bwindows|\bвиндовс'
        r'|\bmac|\bмак\b|\bмакбук|\bтелевиз|\bтв\b|\bроутер|\blinux|\bлинукс|\bтелефон|\bсмартфон|\bconnect'
        r'|\binstall|\bset ?up|\blink\b|\bkey\b|' + _IOS.pattern,
        False,
    ),
    ('balance', r'\bбаланс|\bпополн|\bсчет\b|\bсчета\b|\bсбп\b|\bbalance|\btop ?up|\bdeposit', False),
    ('referral', r'\bпригла[сш]|\bреферал|\bрефк|\bреф\b|\bпартнерк|\binvite|\breferral', False),
    ('promo', r'\bпромо|\bкупон|\bскидк|\bpromo|\bcoupon|\bdiscount', False),
    ('rules', r'\bправил|\bоферт|\bсоглашени|\bполитик|\brules\b|\bterms\b', True),
    ('support', r'\bпомо[гщч]|\bвопрос|\bподскаж|\bhelp\b|\bquestion', True),
    ('thanks', r'\bзаработал|\bполучилос|\bвсе (?:\w+ )?работает', True),  # «всё работает» after a fix
    (
        'menu',
        r'^(?:меню|главн\w*(?: меню)?|start|старт|начать|назад|домой|подписк\w*|моя подписка|статус|ок|окей|ok'
        r'|хорошо|понял\w*|понятно|ясно|ладно|ага|угу|да|нет|menu|home|back|yes|no)$',
        True,
    ),
    ('thanks', _THANKS, True),
]
_COMPILED = [(name, re.compile(pattern), short_only) for name, pattern, short_only in _INTENTS]
# Paid, and the subscription works: the payment went through, the rest of the message is the question.
_AFTER_PAYMENT = ('problem', 'renew', 'trial', 'devices', 'tariff', 'connect')


def normalize(text: str) -> str:
    """Lower case, «ё» as «е», words only: «Не работает VPN!!» → «не работает vpn»."""
    return ' '.join(re.findall(r'[a-zа-я0-9]+', text.lower().replace('ё', 'е')))


def detect_intent(text: str) -> tuple[list[str], bool, str]:
    """The topics of a typed message, first one first; whether it is long; its words without the greeting."""
    words = _GREETING.sub('', normalize(text)).strip()
    if not words:
        return ['menu'], False, ''  # «Здравствуйте» alone: the menu shows the state and what to do
    is_long = len(words.split()) >= LONG_MESSAGE_WORDS
    topics = [
        name
        for name, pattern, short_only in _COMPILED
        if not (is_long and short_only) and pattern.search(words)
    ]
    return topics, is_long, words


class _Ctx:
    """The person and their subscription, as one reply needs them."""

    def __init__(self, user: User, db: AsyncSession, topics: list[str], words: str):
        self.user, self.db, self.topics, self.words = user, db, topics, words
        self.texts = get_texts(user.language)
        self.sub = getattr(user, 'subscription', None)
        self.status = (getattr(self.sub, 'actual_status', '') or '').lower() if self.sub else ''
        self.working = self.status in ('active', 'trial')
        self.trial = bool(self.sub and getattr(self.sub, 'is_trial', False))
        self.tariff = _loaded_tariff(self.sub) if self.sub and settings.is_tariffs_mode() else None
        self.daily = bool(self.tariff and getattr(self.tariff, 'is_daily', False))

    def t(self, key: str, default: str) -> str:
        return self.texts.t(key, default)

    def price(self, kopeks: int) -> str:
        return self.texts.format_price(kopeks or 0)

    async def card(self) -> str:
        """The status from the main menu, word for word."""
        trial_days = await _trial_days_if_available(self.db, self.user)
        price_from = await _monthly_price_from(self.db, self.user) if trial_days else ''
        return _get_subscription_status(self.user, self.texts, self.tariff, trial_days=trial_days, price_from=price_from)

    def menu_first_row(self) -> list[InlineKeyboardButton]:
        """The main menu's first button: the next step for this state (try, buy, renew, change the tariff)."""
        keyboard = build_main_menu_keyboard(
            self.user.language,
            subscription=self.sub,
            balance_kopeks=self.user.balance_kopeks,
            has_had_paid_subscription=self.user.has_had_paid_subscription,
            auth_type=getattr(self.user, 'auth_type', None),
        )
        return keyboard.inline_keyboard[0]

    def home(self) -> InlineKeyboardButton:
        return InlineKeyboardButton(text=self.t('BACK_TO_MENU', '🏠 В главное меню'), callback_data='back_to_menu')

    def support(self) -> InlineKeyboardButton | None:
        return write_support_button(self.texts) if _is_support_enabled() else None

    def hint(self, key: str, default: str) -> str:
        """A line that asks to write to support: only when there is a support to write to."""
        return self.t(key, default) if _is_support_enabled() else ''


class _Reply:
    def __init__(self, text: str, *buttons, hint: str = ''):
        self.text, self.hint = text, hint
        self.buttons = [button for button in buttons if button is not None]


async def _blocked(ctx: _Ctx) -> _Reply:
    """No working subscription: its status and the menu's own first step out of it."""
    text = await ctx.card()
    if (ctx.user.balance_kopeks or 0) > 0 and ctx.status != 'limited':
        text += '\n\n' + ctx.t('TEXT_INTENT_BALANCE_READY', '💰 На балансе {balance}. С него можно оплатить подписку.').format(
            balance=ctx.price(ctx.user.balance_kopeks)
        )
    return _Reply(text, *ctx.menu_first_row(), ctx.support())


async def _problem(ctx: _Ctx) -> _Reply:
    if not ctx.working:
        return await _blocked(ctx)
    hint = ctx.hint(
        'TEXT_INTENT_PROBLEM_HINT',
        'Напишите нам, что не открывается, на каком устройстве и с каким оператором, а мы поможем разобраться.',
    )
    return _Reply(await ctx.card(), ctx.support(), ctx.home(), hint=hint)


async def _payment(ctx: _Ctx) -> _Reply:
    balance = ctx.user.balance_kopeks or 0
    if ctx.status == 'limited' or (balance > 0 and not ctx.working):
        return await _blocked(ctx)  # VPN off for the gigabytes, or the money is there and nothing is bought yet
    follow = next((name for name in ctx.topics if name in _AFTER_PAYMENT), None) if ctx.working else None
    if follow:
        return await _REPLIES[follow](ctx)  # «оплатил, но не работает», «оплатила, как добавить ссылку»
    if ctx.sub and ctx.status != 'pending':
        # The status first, word for word as in the menu: «купил на 30 дней, а написано, что истекла».
        line = ctx.t('TEXT_INTENT_BALANCE_LINE', '💰 На балансе {balance}').format(balance=ctx.price(balance))
        text = f'{await ctx.card()}\n{line}'
    else:
        text = ctx.t('TEXT_INTENT_BALANCE', '💰 <b>На балансе {balance}</b>').format(balance=ctx.price(balance))
    hint = ctx.hint(
        'TEXT_INTENT_PAYMENT_HINT',
        'Обычно деньги приходят сразу после оплаты. Если их до сих пор нет, напишите нам и приложите чек, '
        'а мы найдём ваш платёж и зачислим его на баланс.',
    )
    balance_button = icon_button(
        'balance',
        ctx.t('MAIN_MENU_BTN_BALANCE', 'Баланс: {balance}').format(balance=ctx.price(balance)),
        callback_data='menu_balance',
    )
    return _Reply(text, ctx.support(), balance_button, hint=hint)


async def _renew(ctx: _Ctx) -> _Reply:
    renew = icon_button('renew', ctx.t('MAIN_MENU_BTN_RENEW', 'Продлить подписку'), callback_data='subscription_extend')
    if ctx.status == 'limited':
        # Renewing does not bring the gigabytes back; the card says so, the tariff change comes first.
        return _Reply(await ctx.card(), *ctx.menu_first_row(), renew)
    if not ctx.working:
        return await _blocked(ctx)
    card = await ctx.card()
    if ctx.trial:
        buy = icon_button('buy', ctx.t('MAIN_MENU_BTN_BUY', 'Купить подписку'), callback_data='menu_buy', style=STYLE_PAY)
        return _Reply(card, buy, ctx.home())
    if ctx.daily:
        note = ctx.t(
            'TEXT_INTENT_DAILY_NOTE', 'Суточный тариф продлевать не нужно: оплата списывается с баланса каждый день.'
        )
        topup = InlineKeyboardButton(
            text=ctx.t('BALANCE_TOPUP', '💳 Пополнить баланс'), callback_data='balance_topup', style=STYLE_PAY
        )
        return _Reply(f'{card}\n\n{note}', topup, ctx.home())
    note = ctx.t('TEXT_INTENT_RENEW_NOTE', 'После продления новые дни добавятся к текущим.')
    return _Reply(f'{card}\n\n{note}', renew.model_copy(update={'style': STYLE_PAY}), ctx.home())


async def _price(ctx: _Ctx) -> _Reply:
    price = await _monthly_price_from(ctx.db, ctx.user)
    if price:
        lines = [ctx.t('TEXT_INTENT_PRICE', '💎 <b>Подписка от {price} в месяц</b>').format(price=price)]
    else:
        lines = [ctx.t('TEXT_INTENT_PRICE_NO_PRICE', '💎 <b>Тарифы и цены</b>')]
    trial_days = await _trial_days_if_available(ctx.db, ctx.user)
    tariffs = icon_button('buy', ctx.t('MAIN_MENU_BTN_TARIFFS', 'Тарифы и цены'), callback_data='menu_buy')
    if not trial_days:
        return _Reply(lines[0], tariffs, ctx.home())
    lines.append(
        ctx.t('TEXT_INTENT_PRICE_TRIAL', 'Первые {days} бесплатно.').format(
            days=format_days_declension(trial_days, ctx.user.language)
        )
    )
    trial = icon_button(
        'trial', ctx.t('MAIN_MENU_BTN_TRIAL', 'Попробовать бесплатно'), callback_data='menu_trial', style=STYLE_PAY
    )
    return _Reply('\n'.join(lines), tariffs, trial)


async def _tariff(ctx: _Ctx) -> _Reply:
    if ctx.status == 'limited' or (ctx.sub and not ctx.working and ctx.status != 'pending'):
        return await _blocked(ctx)
    if not ctx.working:
        return await _price(ctx)
    card = await ctx.card()
    if ctx.trial:
        buy = icon_button('buy', ctx.t('MAIN_MENU_BTN_BUY', 'Купить подписку'), callback_data='menu_buy', style=STYLE_PAY)
        return _Reply(card, buy, ctx.home())
    change = icon_button(
        'tariff',
        ctx.t('MAIN_MENU_BTN_CHANGE_TARIFF', 'Сменить тариф'),
        callback_data='tariff_switch' if ctx.daily else 'instant_switch',
    )
    mine = icon_button('subscription', ctx.t('MAIN_MENU_BTN_SUBSCRIPTION', 'Моя подписка'), callback_data='menu_subscription')
    return _Reply(card, change, mine)


async def _connect(ctx: _Ctx) -> _Reply:
    if not ctx.working:
        return await _blocked(ctx)
    text = ctx.t(
        'TEXT_INTENT_CONNECT',
        '🪐 <b>Подключиться</b>\n1. Нажмите «Подключиться».\n2. Установите приложение.\n'
        '3. Добавьте в него подписку одной кнопкой.',
    )
    ios = ios_happ_guide_button(ctx.texts) if _IOS.search(ctx.words) else None
    return _Reply(text, connect_button(ctx.texts, ctx.sub), ios or ctx.home())


async def _devices(ctx: _Ctx) -> _Reply:
    if not ctx.working and ctx.status != 'limited':
        return await _blocked(ctx)
    devices = icon_button(
        'devices', ctx.t('SUBSCRIPTION_BTN_DEVICES', 'Устройства'), callback_data='subscription_manage_devices'
    )
    return _Reply(await ctx.card(), devices, connect_button(ctx.texts, ctx.sub, style=None))


async def _trial(ctx: _Ctx) -> _Reply:
    if is_trial_available(
        ctx.sub, has_had_paid_subscription=ctx.user.has_had_paid_subscription, auth_type=getattr(ctx.user, 'auth_type', None)
    ):
        tariffs = icon_button('buy', ctx.t('MAIN_MENU_BTN_TARIFFS', 'Тарифы и цены'), callback_data='menu_buy')
        return _Reply(await ctx.card(), *ctx.menu_first_row(), tariffs)
    if ctx.trial and ctx.working:
        buy = icon_button('buy', ctx.t('MAIN_MENU_BTN_BUY', 'Купить подписку'), callback_data='menu_buy')
        return _Reply(await ctx.card(), connect_button(ctx.texts, ctx.sub), buy)
    tariffs = icon_button('buy', ctx.t('MAIN_MENU_BTN_TARIFFS', 'Тарифы и цены'), callback_data='menu_buy')
    return _Reply(ctx.t('TEXT_INTENT_TRIAL_USED', '🎁 <b>Бесплатные дни уже были использованы</b>'), tariffs, ctx.home())


async def _balance(ctx: _Ctx) -> _Reply:
    text = ctx.t('TEXT_INTENT_BALANCE', '💰 <b>На балансе {balance}</b>').format(balance=ctx.price(ctx.user.balance_kopeks))
    topup = InlineKeyboardButton(
        text=ctx.t('BALANCE_TOPUP', '💳 Пополнить баланс'), callback_data='balance_topup', style=STYLE_PAY
    )
    return _Reply(text, topup, ctx.home())


async def _referral(ctx: _Ctx) -> _Reply | None:
    if not settings.is_referral_program_enabled():
        return None
    invite = icon_button('referral', ctx.t('MAIN_MENU_BTN_REFERRAL', 'Пригласить друга'), callback_data='menu_referrals')
    return _Reply(ctx.t('TEXT_INTENT_REFERRAL', '🤝 Пригласите друга по ссылке и получайте бонусы.'), invite, ctx.home())


async def _promo(ctx: _Ctx) -> _Reply:
    promo = icon_button('promocode', ctx.t('INFO_MENU_BTN_PROMOCODE', 'Промокод'), callback_data='menu_promocode')
    return _Reply(ctx.t('TEXT_INTENT_PROMO', '🎫 Нажмите кнопку и отправьте промокод.'), promo, ctx.home())


async def _refund(ctx: _Ctx) -> _Reply | None:
    if not _is_support_enabled():
        return None
    text = ctx.t('TEXT_INTENT_REFUND', 'Напишите нам, что случилось, а мы поможем вернуть деньги.')
    return _Reply(text, ctx.support(), ctx.home())


async def _thanks(ctx: _Ctx) -> _Reply:
    return _Reply(ctx.t('TEXT_INTENT_THANKS', 'Рады помочь! Если возникнут вопросы, вы всегда можете обратиться к нам.'), ctx.home())


_REPLIES = {
    'refund': _refund,
    'payment': _payment,
    'problem': _problem,
    'renew': _renew,
    'trial': _trial,
    'devices': _devices,
    'tariff': _tariff,
    'price': _price,
    'connect': _connect,
    'balance': _balance,
    'referral': _referral,
    'promo': _promo,
    'thanks': _thanks,
}


def _keyboard(rows: list[list[InlineKeyboardButton]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=keep_single_accent([row for row in rows if row]))


def _is_support_or_home(button: InlineKeyboardButton) -> bool:
    if button.callback_data in ('menu_support', 'back_to_menu'):
        return True
    return bool(button.url) and button.url == _direct_support_url()


def _greeting(user: User, texts) -> str:
    """«Здравствуйте, Анна! …» with the first word of letters from the Telegram name; without a name if it has none."""
    name = _NAME.search(user.first_name or '')  # «Анна 🌸» → «Анна»; emoji or digits only → no name
    if name:
        return texts.t(
            'TEXT_INTENT_GREETING_NAME',
            'Здравствуйте, {name}! Расскажите, с чем вам помочь, а мы сразу подскажем, что делать.',
        ).format(name=name.group(0))
    return texts.t(
        'TEXT_INTENT_GREETING', 'Здравствуйте! Расскажите, с чем вам помочь, а мы сразу подскажем, что делать.'
    )


def _send_button(texts) -> InlineKeyboardButton:
    return icon_button('send', texts.t('TEXT_INTENT_SEND_BUTTON', 'Отправить в поддержку'), callback_data=SEND_CALLBACK)


async def handle_text_message(message: types.Message, db_user: User | None = None, db: AsyncSession | None = None):
    """Any text or photo outside an input step: answer by its topic instead of «не понимаю» or silence."""
    photo = bool(message.photo)
    if db_user is None or db is None:
        language = db_user.language if db_user else settings.DEFAULT_LANGUAGE
        texts = get_texts(language)
        await message.answer(
            texts.t('TEXT_INTENT_UNKNOWN_NO_SUPPORT', 'Мы не совсем поняли, что вам нужно. Выберите раздел в меню.'),
            reply_markup=get_back_keyboard(language),
        )
        return

    if photo and message.media_group_id and await RateLimitCache.is_rate_limited(
        db_user.id, f'album_{message.media_group_id}', limit=1, window=60
    ):
        # shortcut: one answer per album, only its first photo goes to support (as in the question form);
        # collect the whole album if people often send several screenshots at once.
        return

    topics, is_long, words = detect_intent(message.text or message.caption or '')
    if photo:
        # A screenshot goes to support as it is: its caption only picks the reply above the offer.
        topics = [name for name in topics if name in _REPLIES]
    intent = topics[0] if topics else None
    note_intent(intent)
    texts = get_texts(db_user.language)

    if intent == 'menu':
        menu_text, keyboard = await build_main_menu(db, db_user)
        if not words and _GREETING.match(normalize(message.text or '')):
            # «Здравствуйте» and nothing else: the person came to talk, the menu alone says nothing back.
            menu_text = f'{_greeting(db_user, texts)}\n\n{menu_text}'
        await message.answer(menu_text, reply_markup=keyboard, parse_mode='HTML')
        return
    if intent == 'support':
        if _is_support_enabled():
            text, keyboard = support_screen(db_user.language)
            await message.answer(text, reply_markup=keyboard, parse_mode='HTML')
            return
        intent = None
        note_intent(intent)
    if intent == 'rules':
        await message.answer(await get_rules(db_user.language), reply_markup=get_back_keyboard(db_user.language))
        return

    ctx = _Ctx(db_user, db, topics, words)
    reply = await _REPLIES[intent](ctx) if intent in _REPLIES else None

    if (is_long or photo) and _is_support_enabled() and SupportSettingsService.is_tickets_enabled():
        # The person already wrote or showed what happened: one tap sends it to support as a question.
        if photo:
            offer = texts.t(
                'TEXT_INTENT_PHOTO_OFFER',
                'Отправьте этот скриншот в поддержку одной кнопкой, а мы ответим вам в этом чате.',
            )
        else:
            offer = texts.t(
                'TEXT_INTENT_SEND_OFFER',
                'Отправьте это сообщение в поддержку одной кнопкой, а мы ответим вам в этом чате.',
            )
        text = f'{reply.text}\n\n{offer}' if reply else offer
        rows = [[button] for button in (reply.buttons if reply else []) if not _is_support_or_home(button)]
        rows.append([_send_button(texts)])
        if not reply:
            rows.append([ctx.home()])
        # A reply quotes the message: the button reads its text from there.
        await message.reply(text, reply_markup=_keyboard(rows), parse_mode='HTML')
        return

    if reply is None:
        if _is_support_enabled():
            text = texts.t('UNKNOWN_COMMAND_MESSAGE', 'Мы не совсем поняли, что вам нужно. Выберите раздел в меню или напишите нам подробнее, а мы ответим в этом чате.')
        else:
            text = texts.t('TEXT_INTENT_UNKNOWN_NO_SUPPORT', 'Мы не совсем поняли, что вам нужно. Выберите раздел в меню.')
        support = _support_button(texts) if _is_support_enabled() else None
        reply = _Reply(text, ctx.home(), support)

    text = f'{reply.text}\n\n{reply.hint}' if reply.hint else reply.text
    await message.answer(text, reply_markup=_keyboard([[button] for button in reply.buttons]), parse_mode='HTML')


def _ticket_title(body: str) -> str:
    line = ' '.join(body.split())
    return line if len(line) <= 60 else line[:57].rsplit(' ', 1)[0] + '…'


async def send_text_to_support(callback: types.CallbackQuery, db_user: User, db: AsyncSession):
    """«Отправить в поддержку» under a long message or a screenshot: a new question from it, or a reply to the open one."""
    texts = get_texts(db_user.language)
    source = getattr(callback.message, 'reply_to_message', None)
    body = ((source.text or source.caption or '') if source else '').strip()[:TICKET_TEXT_LIMIT]
    photo = source.photo[-1].file_id if source and source.photo else None
    if not body and not photo:
        await callback.answer(
            texts.t('TEXT_INTENT_SEND_LOST', 'Не нашли это сообщение. Напишите его ещё раз.'), show_alert=True
        )
        return
    if await RateLimitCache.is_rate_limited(db_user.id, SEND_CALLBACK, limit=1, window=5):
        await callback.answer()  # a second tap while the first one is being sent
        return

    blocked_until = await TicketCRUD.is_user_globally_blocked(db, db_user.id)
    if blocked_until:
        if blocked_until.year > 9999 - 1:
            alert = texts.t('USER_BLOCKED_FOREVER', 'Вы заблокированы для обращений в поддержку.')
        else:
            alert = texts.t('USER_BLOCKED_UNTIL', 'Вы заблокированы до {time}').format(
                time=blocked_until.strftime('%d.%m.%Y %H:%M')
            )
        await callback.answer(alert, show_alert=True)
        return

    open_tickets = await TicketCRUD.get_user_tickets_by_statuses(
        db, db_user.id, [TicketStatus.OPEN.value, TicketStatus.ANSWERED.value], limit=1
    )
    ticket = open_tickets[0] if open_tickets else None
    if ticket and ticket.is_user_reply_blocked:
        await callback.answer(
            texts.t('TICKET_CLOSED_NO_REPLY', '❌ Тикет закрыт, ответить невозможно.'), show_alert=True
        )
        return
    if ticket and ticket.is_answered and ticket.updated_at < datetime.now(UTC) - timedelta(days=STALE_ANSWER_DAYS):
        # Support answered days ago: the new message is most likely about something else.
        await TicketCRUD.close_ticket(db, ticket.id)
        ticket = None

    added = ticket is not None
    media = {'media_type': 'photo', 'media_file_id': photo, 'media_caption': source.caption} if photo else {}
    try:
        if ticket:
            # One open question at a time (as in the question form): the message goes into it.
            await TicketMessageCRUD.add_message(db, ticket.id, db_user.id, body, is_from_admin=False, **media)
            done = texts.t('TEXT_INTENT_ADDED', '✅ <b>Сообщение добавлено к вопросу #{id}</b>\nМы ответим в этом чате.')
        else:
            title = _ticket_title(body) or texts.t('TEXT_INTENT_PHOTO_TITLE', 'Скриншот')
            ticket = await TicketCRUD.create_ticket(db, db_user.id, title, body, 'normal', **media)
            done = texts.t('TEXT_INTENT_SENT', '✅ <b>Вопрос #{id} отправлен</b>\nМы ответим в этом чате.')
    except Exception as error:
        logger.error('Не удалось отправить сообщение в поддержку', user_id=db_user.id, error=error)
        await callback.answer(
            texts.t('TICKET_CREATE_ERROR', '❌ Произошла ошибка при создании тикета. Попробуйте позже.'), show_alert=True
        )
        return

    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=texts.t('VIEW_TICKET', '👁️ Посмотреть тикет'), callback_data=f'view_ticket_{ticket.id}')],
            [InlineKeyboardButton(text=texts.t('BACK_TO_MENU', '🏠 В главное меню'), callback_data='back_to_menu')],
        ]
    )
    try:
        await callback.message.edit_text(done.format(id=ticket.id), reply_markup=keyboard, parse_mode='HTML')
    except Exception as error:
        logger.warning('Не удалось обновить сообщение после отправки в поддержку', error=error)
        await callback.message.answer(done.format(id=ticket.id), reply_markup=keyboard, parse_mode='HTML')
    await callback.answer()

    if added:
        await notify_admins_about_ticket_reply(
            ticket, body, db, media_file_id=photo, media_type=media.get('media_type')
        )
    else:
        await notify_admins_about_new_ticket(ticket, db)
