from __future__ import annotations

import asyncio
import logging
from typing import Any, Dict, Iterable, Optional, Sequence

import aiomysql

from data import config


logger = logging.getLogger(__name__)


class Database:
    """Simple wrapper around :mod:`aiomysql` connection pooling."""

    def __init__(self) -> None:
        self.pool: Optional[aiomysql.Pool] = None
        self._pool_lock = asyncio.Lock()
        self._pool_config: Dict[str, Any] | None = None

    async def init_pool(
        self,
        *,
        host: str,
        user: str,
        password: str,
        db: str,
        port: int = 3306,
        minsize: int = 1,
        maxsize: int = 10,
        autocommit: bool = True,
        pool_recycle: int = 3600,
        charset: str = "utf8mb4",
    ) -> aiomysql.Pool:
        """Create (or reuse) a connection pool."""

        pool_kwargs: Dict[str, Any] = {
            "host": host,
            "user": user,
            "password": password,
            "db": db,
            "port": port,
            "minsize": minsize,
            "maxsize": maxsize,
            "autocommit": autocommit,
            "pool_recycle": pool_recycle,
            "charset": charset,
        }

        async with self._pool_lock:
            if self.pool and not self.pool._closed:
                return self.pool

            self.pool = await aiomysql.create_pool(**pool_kwargs)
            self._pool_config = pool_kwargs

        logger.info("MySQL connection pool initialised (size=%s)", maxsize)
        return self.pool

    async def close_pool(self) -> None:
        """Close the current pool if it exists."""

        async with self._pool_lock:
            if not self.pool:
                return

            self.pool.close()
            await self.pool.wait_closed()
            self.pool = None
            logger.info("MySQL connection pool closed")

    async def _ensure_pool(self) -> aiomysql.Pool:
        if self.pool and not self.pool._closed:
            return self.pool

        if not self._pool_config:
            raise RuntimeError("Database pool has not been initialised")

        return await self.init_pool(**self._pool_config)

    async def execute(self, query: str, params: Optional[Sequence[Any]] = None) -> None:
        """Execute a statement that does not return rows."""

        pool = await self._ensure_pool()
        async with pool.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute(query, params or ())

    async def executemany(self, query: str, params_list: Iterable[Sequence[Any]]) -> None:
        """Execute the same query for multiple parameter sets."""

        pool = await self._ensure_pool()
        async with pool.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.executemany(query, params_list)

    async def fetchone(self, query: str, params: Optional[Sequence[Any]] = None) -> Optional[Dict[str, Any]]:
        """Fetch the first row for ``query``."""

        pool = await self._ensure_pool()
        async with pool.acquire() as conn:
            async with conn.cursor(aiomysql.DictCursor) as cur:
                await cur.execute(query, params or ())
                return await cur.fetchone()

    async def fetchall(self, query: str, params: Optional[Sequence[Any]] = None) -> Sequence[Dict[str, Any]]:
        """Fetch all rows for ``query``."""

        pool = await self._ensure_pool()
        async with pool.acquire() as conn:
            async with conn.cursor(aiomysql.DictCursor) as cur:
                await cur.execute(query, params or ())
                return await cur.fetchall()

    async def check_connection(self) -> None:
        """Ensure the pool is alive and recreate it if necessary."""

        try:
            pool = await self._ensure_pool()
        except Exception as exc:  # pragma: no cover - logging aid
            logger.error("Unable to ensure database connection: %s", exc)
            raise

        async with pool.acquire() as conn:
            try:
                await conn.ping()
            except Exception:  # pragma: no cover - defensive fallback
                logger.warning("MySQL connection ping failed; recreating pool", exc_info=True)
                await self._recreate_pool()

    async def _recreate_pool(self) -> None:
        if not self._pool_config:
            raise RuntimeError("Pool configuration missing; cannot recreate connection pool")

        await self.close_pool()
        await self.init_pool(**self._pool_config)


db = Database()


async def setup_database() -> None:
    await db.init_pool(
        host=config.DB_HOST,
        user=config.DB_USER,
        password=config.DB_PASS,
        db=config.DB_NAME,
        port=config.DB_PORT,
    )
