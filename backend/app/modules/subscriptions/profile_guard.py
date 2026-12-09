import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from contextvars import ContextVar

from sqlalchemy import text
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession

from app.core.db.panel_profile_locks import (
    PANEL_PROFILE_LOCK_NAMESPACE,
    PROFILE_LOCK_ENGINE_KEY,
    PanelProfileBusyError,
    try_profile_transaction_lock,
)

_held: ContextVar[tuple[tuple[int, object, AsyncSession], ...]] = ContextVar(
    "paid_traffic_cycle_profile_locks", default=()
)


@asynccontextmanager
async def profile_guard(
    session: AsyncSession, panel_id: int, *, managed: bool = True
) -> AsyncIterator[None]:
    task = asyncio.current_task()
    if not managed or (panel_id, task, session) in _held.get():
        yield
        return
    bind = session.bind
    engine = session.info.get(PROFILE_LOCK_ENGINE_KEY)
    if engine is None:
        engine = bind.engine if isinstance(bind, AsyncConnection) else bind
    if not isinstance(engine, AsyncEngine):
        raise RuntimeError("Managed profile requires an async database engine")
    params = {"ns": PANEL_PROFILE_LOCK_NAMESPACE, "id": panel_id}
    try:
        conn = await engine.connect()
    except PoolTimeoutError as error:
        raise PanelProfileBusyError() from error
    try:
        try:
            acquired = await conn.scalar(text("SELECT pg_try_advisory_lock(:ns,:id)"), params)
        except BaseException:
            await conn.invalidate()
            raise
        if not acquired:
            raise PanelProfileBusyError()
        token = _held.set((*_held.get(), (panel_id, task, session)))
        try:
            await conn.commit()
            yield
        finally:
            _held.reset(token)
            try:
                released = await conn.scalar(text("SELECT pg_advisory_unlock(:ns,:id)"), params)
                await conn.commit()
                if not released:
                    await conn.invalidate()
            except BaseException:
                # A session lock must never be returned still held to the pool.
                await conn.invalidate()
                raise
    finally:
        await conn.close()


async def guard_in_transaction(
    session: AsyncSession, panel_id: int, *, managed: bool = True
) -> None:
    if managed and (panel_id, asyncio.current_task(), session) not in _held.get():
        await try_profile_transaction_lock(session, panel_id)
