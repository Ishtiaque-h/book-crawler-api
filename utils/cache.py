import json
from redis.asyncio import Redis
from redis.exceptions import RedisError
from utils.settings import settings
from prometheus_client import Counter

CACHE_OPERATIONS = Counter(
    "book_cache_operations_total",
    "Tracked book cache operation outcomes",
    ["outcome"],
)

# Track these outcomes:
# Outcome	When to increment
# hit	Cached data successfully retrieved
# miss	Cache key doesn't exist
# read_error	Cache retrieval or decoding fails
# write_error	Cache population fails
# invalidation_success	Cache deletion executes successfully
# invalidation_error	Cache deletion fails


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
            CACHE_OPERATIONS.labels(outcome="miss").inc()
            return None

        book = json.loads(cached)
        CACHE_OPERATIONS.labels(outcome="hit").inc()
        return book

    except (RedisError, json.JSONDecodeError):
        CACHE_OPERATIONS.labels(outcome="read_error").inc()
        return None

async def cache_book(book_id: str, book: dict):
    try:
        await cache_client.set(
            book_cache_key(book_id),
            json.dumps(book),
            ex=settings.CACHE_TTL_SECONDS,
        )

    except RedisError:
        CACHE_OPERATIONS.labels(outcome="write_error").inc()
        pass

async def invalidate_cached_book(book_id: str, redis_client: Redis | None = None) -> bool:
    client = redis_client if redis_client is not None else cache_client
    cache_key = book_cache_key(book_id)
    try:
        await client.delete(cache_key)
        CACHE_OPERATIONS.labels(outcome="invalidation_success").inc()
        return True
    
    except RedisError:
        CACHE_OPERATIONS.labels(outcome="invalidation_error").inc()
        return False