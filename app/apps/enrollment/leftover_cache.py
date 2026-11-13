"""
Redis cache of each enrollment's latest usage-derived leftover bundles.

Source: quota hot-path N+1 fix. Scope: ``Enrollment.get_leftover_bundles_map``
(reads) and ``Usage`` save (writes). Verification: tests/test_leftover_cache.py.

What is cached is only the *latest usage* leftover (``None`` = no usage yet, so
the caller falls back to ``Enrollment.bundles``). Editing an enrollment therefore
never needs invalidation; only a new ``Usage`` changes the value.

Entries carry the usage timestamp and are written compare-and-set in Lua: a
slow reader that loaded an older usage can never overwrite a newer entry, so
cache fill and usage write-through cannot race into drift. Redis is optional:
every failure is logged and degrades to the database path. Entries expire
after ``LEFTOVER_CACHE_TTL_SECONDS`` as a safety net for a write-through that
could not reach Redis.
"""

import json
import logging
import os
from datetime import datetime

from redis.asyncio import Redis

from server.config import Settings

from .schemas import Bundle

logger = logging.getLogger(__name__)

KEY_PREFIX = "saas:leftover:"
TTL_SECONDS = int(os.getenv("LEFTOVER_CACHE_TTL_SECONDS", "300"))

# Write only if the stored usage timestamp is not newer than ours.
_SET_IF_NEWER = """
local cur = redis.call('HGET', KEYS[1], 'ts')
if cur and tonumber(cur) > tonumber(ARGV[1]) then return 0 end
redis.call('HSET', KEYS[1], 'ts', ARGV[1], 'v', ARGV[2])
redis.call('EXPIRE', KEYS[1], ARGV[3])
return 1
"""

_client: Redis | None = None


def set_client(client: Redis | None) -> None:
    """Inject a client (tests), or ``None`` to reset to the configured one."""
    global _client
    _client = client


def _get_client() -> Redis | None:
    global _client
    if _client is None and Settings.redis_uri:
        _client = Redis.from_url(
            Settings.redis_uri,
            socket_timeout=0.25,
            socket_connect_timeout=0.25,
        )
    return _client


def usage_ts(created_at: datetime | None) -> int:
    """Millisecond ordering key (the precision MongoDB stores)."""
    return int(created_at.timestamp() * 1000) if created_at else 0


def _encode(bundles: list[Bundle] | None) -> str:
    if bundles is None:
        return "null"
    return json.dumps([b.model_dump(mode="json") for b in bundles])


def _decode(raw: bytes | str) -> list[Bundle] | None:
    data = json.loads(raw)
    return None if data is None else [Bundle.model_validate(b) for b in data]


async def get_many(
    enrollment_ids: list[str],
) -> dict[str, list[Bundle] | None]:
    """
    Cached entries in one round trip. Missing ids are absent from the result;
    an id mapped to ``None`` is a cached "no usage yet".
    """
    client = _get_client()
    if client is None or not enrollment_ids:
        return {}
    try:
        async with client.pipeline(transaction=False) as pipe:
            for uid in enrollment_ids:
                pipe.hget(KEY_PREFIX + uid, "v")
            raw_values = await pipe.execute()
        return {
            uid: _decode(raw)
            for uid, raw in zip(enrollment_ids, raw_values, strict=True)
            if raw is not None
        }
    except Exception:
        logger.warning("leftover cache read failed; using database", exc_info=True)
        return {}


async def invalidate(enrollment_ids: list[str]) -> bool:
    """
    Remove entries so the next reader loads the database. ``True`` when done
    (or when there is no cache), ``False`` when Redis could not be reached.
    """
    client = _get_client()
    if client is None or not enrollment_ids:
        return True
    try:
        await client.delete(*[KEY_PREFIX + uid for uid in enrollment_ids])
    except Exception:
        logger.warning("leftover cache invalidate failed", exc_info=True)
        return False
    return True


async def set_many(
    entries: dict[str, tuple[int, list[Bundle] | None]],
) -> bool:
    """
    Store ``{enrollment_id: (usage_ts, bundles)}`` unless a newer entry exists.

    ``True`` when written (or when there is no cache), ``False`` when Redis
    failed; most callers ignore it (the entry then expires by itself).
    """
    client = _get_client()
    if client is None or not entries:
        return True
    try:
        async with client.pipeline(transaction=False) as pipe:
            for uid, (ts, bundles) in entries.items():
                pipe.eval(
                    _SET_IF_NEWER,
                    1,
                    KEY_PREFIX + uid,
                    ts,
                    _encode(bundles),
                    TTL_SECONDS,
                )
            await pipe.execute()
    except Exception:
        logger.warning("leftover cache write failed", exc_info=True)
        return False
    return True
