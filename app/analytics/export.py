"""Events of one UTC day as JSONL, one event per line.

    docker compose exec bot python -m app.analytics.export 2026-12-18 > 2026-12-18.jsonl
"""

import asyncio
import json
import sys
from datetime import UTC, date, datetime, time, timedelta

from sqlalchemy import select

from app.database.database import AsyncSessionLocal
from app.database.models import AnalyticsEvent


async def export(day: date) -> None:
    start = datetime.combine(day, time(), UTC)
    async with AsyncSessionLocal() as db:
        rows = await db.stream_scalars(
            select(AnalyticsEvent)
            .where(AnalyticsEvent.ts >= start, AnalyticsEvent.ts < start + timedelta(days=1))
            .order_by(AnalyticsEvent.ts)
        )
        async for row in rows:
            record = {column.name: getattr(row, column.name) for column in AnalyticsEvent.__table__.columns}
            record['ts'] = row.ts.isoformat()
            sys.stdout.write(json.dumps(record, ensure_ascii=False) + '\n')


if __name__ == '__main__':
    asyncio.run(export(date.fromisoformat(sys.argv[1])))
