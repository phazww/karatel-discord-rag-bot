"""
Модуль подключения к PostgreSQL.
Асинхронный движок (asyncpg) + фабрика сессий.
"""

from collections.abc import AsyncGenerator

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from config import get_settings

# ── Движок и фабрика сессий ──────────────────────────────────

_engine: AsyncEngine | None = None
_session_factory: async_sessionmaker[AsyncSession] | None = None


def get_engine() -> AsyncEngine:
    """Возвращает (и при необходимости создаёт) асинхронный движок."""
    global _engine  # noqa: PLW0603
    if _engine is None:
        cfg = get_settings()
        _engine = create_async_engine(
            url=cfg.database_url,
            pool_size=cfg.db_pool_size,
            max_overflow=cfg.db_max_overflow,
            pool_timeout=cfg.db_pool_timeout,
            pool_pre_ping=True,
            echo=cfg.db_echo,
        )
    return _engine


def get_session_factory() -> async_sessionmaker[AsyncSession]:
    """Возвращает (и при необходимости создаёт) фабрику сессий."""
    global _session_factory  # noqa: PLW0603
    if _session_factory is None:
        _session_factory = async_sessionmaker(
            bind=get_engine(),
            class_=AsyncSession,
            expire_on_commit=False,
        )
    return _session_factory


async def get_session() -> AsyncGenerator[AsyncSession, None]:
    """
    Async-генератор сессий для Dependency Injection.

    Использование::

        async for session in get_session():
            result = await session.execute(...)
    """
    factory = get_session_factory()
    async with factory() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise


async def init_db() -> None:
    """
    Создаёт все таблицы из метаданных (для первичного запуска / тестов).
    В продакшене предпочтительнее Alembic-миграции.
    """
    from models import Base  # noqa: PLC0415 — lazy import для избежания циклов

    engine = get_engine()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)


async def close_db() -> None:
    """Корректно закрывает пул соединений при остановке бота."""
    global _engine, _session_factory  # noqa: PLW0603
    if _engine is not None:
        await _engine.dispose()
        _engine = None
        _session_factory = None
