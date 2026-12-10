"""The client's path through the bot: check each event against the dictionary, write them in batches.

Plan and metric definitions: brand/work/analytics/TRACKING-PLAN.md; events and screens: tracking_plan.yaml.
Collection must never get in the bot's way: every failure here is logged and swallowed.
"""

import asyncio
import re
import uuid
from collections import deque
from contextlib import suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

import structlog
import yaml
from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert

from app.config import settings
from app.database.database import AsyncSessionLocal
from app.database.models import AnalyticsEvent, Subscription, User


logger = structlog.get_logger(__name__)

PLAN = yaml.safe_load(Path(__file__).with_name('tracking_plan.yaml').read_text(encoding='utf-8'))
SCHEMA_VER: int = PLAN['version']
SCREENS: dict[str, str] = PLAN['screens']
KEEP_DAYS, TEXT_DAYS = 180, 90
FLUSH_SECONDS, BATCH, QUEUE_CAP = 2, 500, 50_000
_TYPES = {'string': str, 'integer': int, 'boolean': bool, 'array': list}
_NAMESPACE = uuid.UUID('5f0c1d2e-8a41-4c7b-9a7e-0b6d3c2f1a90')


@dataclass
class Trace:
    """The update being handled: set by the incoming middleware, read when the bot answers."""

    tg_id: int
    via: str  # button, text, command, input, message
    screen: str  # what the bot answers with
    where: str | None = None  # the screen the person was on when acting
    shown_at: datetime | None = None  # when that screen was shown, for dwell time
    trigger: str | None = None  # pressed button as a callback_data pattern
    at: datetime = field(default_factory=lambda: datetime.now(UTC))
    intent: str | None = None
    throttled: bool = False


trace: ContextVar[Trace | None] = ContextVar('analytics_trace', default=None)


def note_intent(intent: str | None) -> None:
    """The text handler says how it understood the message: that is also the screen it answers with."""
    current = trace.get()
    if current:
        current.intent = intent or 'unknown'
        current.screen = f'intent_{current.intent}'


def note_throttled() -> None:
    current = trace.get()
    if current:
        current.throttled = True


_PIECE = re.compile(r'[^:_]+')


def _piece(match: re.Match) -> str:
    piece = match.group(0)
    if not any(char.isdigit() for char in piece):
        return piece
    # Long pieces with digits are tokens and ids: one shape for all of them, so the pattern stays countable.
    return '*' if len(piece) >= 8 else re.sub(r'\d+', '#', piece)


def pattern(data: str) -> str:
    """callback_data without ids: «tariff_select:3» → «tariff_select:#»."""
    return _PIECE.sub(_piece, data)[:64]


def screen_of(trigger: str) -> str:
    return SCREENS.get(trigger) or f'cb:{trigger}'


_EMAIL = re.compile(r'\S+@\S+\.\w+')
_PHONE = re.compile(r'\+?\d[\d\s()-]{8,}\d')
_LONG_NUMBER = re.compile(r'\d{6,}')


def mask(text: str) -> str:
    """Free text without mail, phones, cards and other long numbers, at most 200 characters."""
    text = _EMAIL.sub('[почта]', text)
    text = _PHONE.sub('[телефон]', text)
    return _LONG_NUMBER.sub('[число]', text)[:200]


def _valid(event: str, props: dict) -> bool:
    spec = PLAN['events'].get(event)
    if spec is None:
        return False
    fields = spec.get('props') or {}
    for key, value in props.items():
        if key not in fields or not isinstance(value, _TYPES[fields[key]['type']]):
            return False
    return all(key in props for key, spec_field in fields.items() if spec_field.get('required'))


def _sub_state(status: str | None, is_trial: bool | None) -> str:
    if status in ('active', 'trial'):
        return 'trial' if is_trial or status == 'trial' else 'active'
    if status in ('expired', 'disabled'):
        return 'expired'
    return status or 'new'


class Collector:
    def __init__(self) -> None:
        self.queue: deque[dict] = deque()
        self.written = self.dropped = self.rejected = self._failures = 0
        self._task: asyncio.Task | None = None
        self._cleaned_on = None
        self._warned: set[str] = set()

    def track(
        self,
        event: str,
        tg_id: int | None,
        *,
        screen: str | None = None,
        update_id: int | None = None,
        at: datetime | None = None,
        **props,
    ) -> None:
        if not settings.ANALYTICS_ENABLED or not tg_id:
            return
        props = {key: value for key, value in props.items() if value is not None}
        if not _valid(event, props):
            self.rejected += 1
            if event not in self._warned:
                self._warned.add(event)
                logger.warning('Аналитика: событие не прошло словарь', analytics_event=event, props=list(props))
            return
        # Telegram may deliver the same update twice: the same id then makes the second insert a no-op.
        event_id = uuid.uuid5(_NAMESPACE, f'{update_id}:{event}') if update_id else uuid.uuid4()
        if len(self.queue) >= QUEUE_CAP:
            self.queue.popleft()
            self.dropped += 1
        self.queue.append(
            {
                'event_id': str(event_id),
                'ts': at or datetime.now(UTC),
                'update_id': update_id,
                'tg_id': tg_id,
                'event': event,
                'screen': screen[:80] if screen else None,
                'props': props,
                'schema_ver': SCHEMA_VER,
            }
        )
        if self._task is None or self._task.done():
            with suppress(RuntimeError):  # no running loop: the next event starts the writer
                self._task = asyncio.get_running_loop().create_task(self._run())

    async def _run(self) -> None:
        while True:
            await asyncio.sleep(FLUSH_SECONDS)
            await self.flush()
            await self._cleanup()

    async def flush(self) -> None:
        while self.queue:
            batch = [self.queue.popleft() for _ in range(min(BATCH, len(self.queue)))]
            try:
                async with AsyncSessionLocal() as db:
                    await self._resolve(db, batch)
                    await db.execute(
                        insert(AnalyticsEvent).values(batch).on_conflict_do_nothing(index_elements=['event_id'])
                    )
                    await db.commit()
            except BaseException as error:
                # Put the batch back with the same ids: the next try cannot double it.
                self.queue.extendleft(reversed(batch))
                if not isinstance(error, Exception):
                    raise
                self._failures += 1
                if self._failures % 30 == 1:  # once a minute while the database is away, not every 2 seconds
                    logger.warning('Аналитика: пачка не записана, повторим', error=error, queue=len(self.queue))
                return
            self.written += len(batch)
            self._failures = 0

    async def _resolve(self, db, batch: list[dict]) -> None:
        tg_ids = {row['tg_id'] for row in batch}
        users = dict(
            (await db.execute(select(User.telegram_id, User.id).where(User.telegram_id.in_(tg_ids)))).all()
        )
        states: dict[int, str] = {}
        if users:
            # shortcut: the newest subscription stands for the person; split by subscription if multi-tariff grows.
            rows = await db.execute(
                select(Subscription.user_id, Subscription.status, Subscription.is_trial)
                .where(Subscription.user_id.in_(users.values()))
                .order_by(Subscription.created_at)
            )
            states = {user_id: _sub_state(status, is_trial) for user_id, status, is_trial in rows.all()}
        admins = set(settings.get_admin_ids())
        for row in batch:
            user_id = users.get(row['tg_id'])
            row['user_id'] = user_id
            row['sub_state'] = states.get(user_id, 'new') if user_id else None
            row['is_internal'] = row['tg_id'] in admins

    async def _cleanup(self) -> None:
        today = datetime.now(UTC).date()
        if self._cleaned_on == today:
            return
        self._cleaned_on = today
        now = datetime.now(UTC)
        try:
            async with AsyncSessionLocal() as db:
                await db.execute(delete(AnalyticsEvent).where(AnalyticsEvent.ts < now - timedelta(days=KEEP_DAYS)))
                await db.execute(
                    update(AnalyticsEvent)
                    .where(AnalyticsEvent.ts < now - timedelta(days=TEXT_DAYS), AnalyticsEvent.props.has_key('text'))
                    .values(props=AnalyticsEvent.props.op('-')('text'))
                )
                await db.commit()
        except Exception as error:
            logger.warning('Аналитика: не удалось удалить старые события', error=error)

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
        await self.flush()

    async def health_lines(self, start: datetime, end: datetime) -> list[str]:
        """Is collection itself healthy: a line for the daily admin report. Its own session: it must not break it."""
        if not settings.ANALYTICS_ENABLED:
            return []
        try:
            async with AsyncSessionLocal() as db:
                total, outside = (
                    await db.execute(
                        select(func.count(), func.count().filter(AnalyticsEvent.screen.like('cb:%'))).where(
                            AnalyticsEvent.ts >= start, AnalyticsEvent.ts < end
                        )
                    )
                ).one()
        except Exception as error:
            logger.warning('Аналитика: не посчитали строку для отчёта', error=error)
            return []
        share = outside / total * 100 if total else 0.0
        return [
            '📈 <b>Сбор пути клиентов</b>',
            f'• Событий за период: {total}, экранов вне словаря: {share:.1f}%',
            f'• С запуска бота: записано {self.written}, потеряно {self.dropped}, отклонено словарём {self.rejected}',
            '',
        ]


collector = Collector()
track = collector.track
