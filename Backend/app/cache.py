from __future__ import annotations

import os
from typing import TypeVar

from pydantic import BaseModel

try:
    import redis
    from redis.exceptions import RedisError
except ImportError:  # pragma: no cover - fallback if redis package isn't installed
    redis = None  # type: ignore[assignment]

    class RedisError(Exception):  # type: ignore[no-redef]
        pass


T = TypeVar("T", bound=BaseModel)

DEFAULT_CACHE_TTL_SECONDS = int(os.getenv("CACHE_TTL_SECONDS", "300"))
CACHE_KEY_PREFIX = "finsight:v1:account"

_redis_client: redis.Redis | None = None
_redis_initialized = False


def account_cache_key(account_id: int, scope: str) -> str:
    return f"{CACHE_KEY_PREFIX}:{account_id}:{scope}"


def get_redis_client() -> redis.Redis | None:
    """Return a lazily-initialized Redis client, or None if REDIS_URL is not set."""
    global _redis_client, _redis_initialized

    if _redis_initialized:
        return _redis_client

    _redis_initialized = True
    redis_url = (os.getenv("REDIS_URL") or "").strip()
    if not redis_url or redis is None:
        _redis_client = None
        return None

    _redis_client = redis.Redis.from_url(
        redis_url,
        decode_responses=True,
        socket_connect_timeout=1.0,
        socket_timeout=1.0,
    )
    return _redis_client


def reset_redis_client_for_tests() -> None:
    global _redis_client, _redis_initialized
    if _redis_client is not None:
        try:
            _redis_client.close()
        except Exception:
            pass
    _redis_client = None
    _redis_initialized = False


def get_cache_health() -> str:
    client = get_redis_client()
    if client is None:
        return "disabled"
    try:
        return "connected" if client.ping() else "degraded"
    except RedisError:
        return "degraded"


def get_cached_model(account_id: int, scope: str, model_cls: type[T]) -> T | None:
    client = get_redis_client()
    if client is None:
        return None
    try:
        raw = client.get(account_cache_key(account_id, scope))
        if raw is None:
            return None
        return model_cls.model_validate_json(raw)
    except (RedisError, ValueError):
        return None


def set_cached_model(
    account_id: int,
    scope: str,
    model: BaseModel,
    ttl_seconds: int = DEFAULT_CACHE_TTL_SECONDS,
) -> bool:
    client = get_redis_client()
    if client is None:
        return False
    try:
        client.setex(
            account_cache_key(account_id, scope),
            ttl_seconds,
            model.model_dump_json(),
        )
        return True
    except RedisError:
        return False


def invalidate_account_cache(account_id: int) -> None:
    """Explicit O(1) multi-key invalidation for all derived views of an account."""
    client = get_redis_client()
    if client is None:
        return
    try:
        client.delete(
            account_cache_key(account_id, "summary"),
            account_cache_key(account_id, "analytics"),
            account_cache_key(account_id, "risk"),
        )
    except RedisError:
        return
