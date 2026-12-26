"""A person without Telegram and e-mail in the Ulya app.

1. «Забрать 3 дня» makes an account for the device itself and starts the trial.
2. Later the person adds an e-mail, or signs in with an e-mail or Telegram that already has an account:
   then join() makes one account of the two.

A device takes the days once: app_trials remembers it even when the person has signed out or the account is gone.
"""

from datetime import UTC, datetime

import structlog
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database.crud.subscription import create_trial_subscription
from app.database.crud.user import (
    _get_or_create_default_promo_group,
    create_unique_referral_code,
    get_user_by_id,
)
from app.database.database import AsyncSessionLocal
from app.database.models import AppTrial, SubscriptionStatus, User
from app.services.account_merge_service import execute_merge
from app.services.app_order_service import in_background
from app.services.subscription_renewal_service import with_admin_notification_service
from app.services.subscription_service import SubscriptionService
from app.services.trial_activation_service import get_trial_params


logger = structlog.get_logger(__name__)

GUEST = 'guest'  # User.auth_type


def is_guest(user: User) -> bool:
    return user.auth_type == GUEST and not (user.telegram_id or user.email)


def guests_allowed() -> bool:
    return (
        settings.APP_GUEST_DAILY_LIMIT > 0
        and not settings.is_trial_disabled_for_user(GUEST)
        and not settings.is_trial_paid_activation_enabled()
        # join() would put the guest's trial next to the paid subscription, and the app shows only one of them.
        and not settings.is_multi_tariff_enabled()
    )


async def create_guest(db: AsyncSession, hwid: str) -> int | None:
    """A new person with the trial. None when the same device has just been given its days by a parallel request."""
    trial = await get_trial_params(db)
    group = await _get_or_create_default_promo_group(db)
    user = User(
        auth_type=GUEST,
        language='ru',
        referral_code=await create_unique_referral_code(db),
        promo_group_id=group.id,
    )
    db.add(user)
    await db.flush()
    user_id = user.id
    first = await db.scalar(
        insert(AppTrial).values(hwid=hwid, user_id=user_id).on_conflict_do_nothing().returning(AppTrial.hwid)
    )
    if not first:
        await db.rollback()
        return None
    # It commits: the person, the mark on the device and the days are saved together or not at all.
    sub = await create_trial_subscription(
        db,
        user_id,
        duration_days=trial.days,
        traffic_limit_gb=trial.traffic_limit_gb,
        device_limit=trial.device_limit,
        connected_squads=(trial.tariff.allowed_squads or None) if trial.tariff else None,
        tariff_id=trial.tariff.id if trial.tariff else None,
    )
    sub.panel_retry_since = datetime.now(UTC)  # should the bot stop right here, the monitoring loop tells the panel
    await db.commit()
    logger.info('App guest created', user_id=user_id)
    return user_id


async def open_trial(user_id: int) -> None:
    """Gives a new guest their link. What the panel does not take now, the monitoring loop sends again."""
    async with AsyncSessionLocal() as db:
        user = await get_user_by_id(db, user_id)
        await SubscriptionService().create_remnawave_user(db, user.subscription)
    in_background(_tell_admins(user_id))


async def _tell_admins(user_id: int) -> None:
    async with AsyncSessionLocal() as db:
        user = await get_user_by_id(db, user_id)
        await with_admin_notification_service(
            lambda service: service.send_trial_activation_notification(db, user, user.subscription)
        )


def _has_plan(user: User) -> bool:
    return bool(user.subscription and user.subscription.status != SubscriptionStatus.PENDING.value)


async def join(db: AsyncSession, mine: User, other: User) -> bool:
    """Makes one account of two, `other` stays. False when a person has to choose what to keep.

    The device key proves that `mine` is theirs, Telegram or the code from the letter proves `other`.
    The caller commits and then calls tell_panel().
    """
    if not is_guest(mine) and (
        mine.telegram_id or (mine.email and other.email) or (_has_plan(mine) and _has_plan(other))
    ):
        return False
    # A guest's days are for new people: they do not extend a subscription that is or was there.
    kept = other if _has_plan(other) else mine
    sub = kept.subscription
    await execute_merge(db, other.id, mine.id, 'primary' if kept is other else 'secondary', provider='app')
    if sub:
        sub.panel_retry_since = datetime.now(UTC)
    return True


def add_email(user: User, email: str) -> None:
    """The person has proved the mailbox is theirs. The caller commits and then calls tell_panel()."""
    user.email, user.email_verified, user.email_verified_at = email, True, datetime.now(UTC)
    if user.auth_type == GUEST:
        user.auth_type = 'email'
    if user.subscription:
        user.subscription.panel_retry_since = datetime.now(UTC)


async def tell_panel(user_id: int) -> None:
    """The panel has to know the new Telegram or e-mail: the sync switches off people it cannot find there."""
    async with AsyncSessionLocal() as db:
        user = await get_user_by_id(db, user_id)
        sub = user.subscription
        if sub and (sub.remnawave_uuid or user.remnawave_uuid):
            await SubscriptionService().update_remnawave_user(db, sub)
