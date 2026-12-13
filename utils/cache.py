import json
from redis.asyncio import Redis
from redis.exceptions import RedisError
from utils.settings import settings


cache_client = Redis.from_url(
    settings.REDIS_URI,
    decode_responses=True,
)

def book_cache_key(book_id: str) -> str:
    return f"book:{book_id}"

async def get_cached_book(book_id: str):
    try:
        cached = await cache_client.get(book_cache_key(book_id))

        if cached is None:
            return None

        return json.loads(cached)

    except (RedisError, json.JSONDecodeError):
        return None

async def cache_book(book_id: str, book: dict):
    try:
        await cache_client.set(
            book_cache_key(book_id),
            json.dumps(book),
            ex=settings.CACHE_TTL_SECONDS,
        )

    except RedisError:
        pass

async def invalidate_cached_book(book_id: str, redis_client: Redis | None = None) -> bool:
    client = redis_client if redis_client is not None else cache_client
    cache_key = book_cache_key(book_id)
    try:
        await client.delete(cache_key)
        return True
    
    except RedisError:
        return False