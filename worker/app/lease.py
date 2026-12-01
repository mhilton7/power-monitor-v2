from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

WORKER_LOCK_ID = 0x504D5632


async def acquire_worker_lease(session: AsyncSession) -> bool:
    if session.bind is not None and session.bind.dialect.name == "postgresql":
        # PostgreSQL releases the lease on both commit and rollback.
        return bool(await session.scalar(select(func.pg_try_advisory_xact_lock(WORKER_LOCK_ID))))
    return True
