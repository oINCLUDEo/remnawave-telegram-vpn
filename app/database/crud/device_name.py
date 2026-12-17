"""Names people give their devices. They live only in the bot, the panel does not know them."""

import hashlib
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.models import DeviceName


DEVICE_NAME_MAX = 30


def device_key(hwid: str) -> str:
    """A short id of a device for buttons and links: a hwid may be longer than they allow."""
    return hashlib.sha256(hwid.encode()).hexdigest()[:16]


async def get_device_names(db: AsyncSession, user_id: int) -> dict[str, str]:
    rows = await db.execute(select(DeviceName.hwid, DeviceName.name).where(DeviceName.user_id == user_id))
    return {hwid: name for hwid, name in rows}


async def set_device_name(db: AsyncSession, user_id: int, hwid: str, name: str | None) -> None:
    """None gives the device its own name back."""
    if name:
        await db.execute(
            insert(DeviceName)
            .values(user_id=user_id, hwid=hwid, name=name)
            .on_conflict_do_update(index_elements=['user_id', 'hwid'], set_={'name': name})
        )
    else:
        await db.execute(delete(DeviceName).where(DeviceName.user_id == user_id, DeviceName.hwid == hwid))
    await db.commit()


def device_title(device: dict[str, Any], names: dict[str, str]) -> str:
    """The name the person gave, otherwise the model."""
    return names.get(device.get('hwid') or '') or device.get('deviceModel') or device.get('platform') or '—'
