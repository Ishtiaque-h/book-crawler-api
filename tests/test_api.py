import json
from prometheus_client import REGISTRY
import asyncio, sys, pytest, pytest_asyncio
from types import SimpleNamespace
from unittest.mock import patch, AsyncMock
from httpx import AsyncClient, ASGITransport
from utils.settings import settings
from api.main import app, limiter, request_logger
from datetime import datetime
from bson import ObjectId
from motor.motor_asyncio import AsyncIOMotorClient
import api.main as api_main
from redis.asyncio import Redis
from redis.exceptions import ConnectionError as RedisConnectionError
import utils.cache as cache_module
from utils.common_crawler import update_book_and_record_change
from unittest.mock import Mock
from pymongo.errors import DuplicateKeyError
from prometheus_client.parser import text_string_to_metric_families


if sys.platform.startswith("win"):
    asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

TEST_DB_NAME = "book_crawler_pytest"

@pytest_asyncio.fixture
async def seeded_test_db(monkeypatch):
    # Safety guard: never allow destructive test cleanup
    # against a non-test database.
    assert "test" in TEST_DB_NAME.lower() or "pytest" in TEST_DB_NAME.lower()

    test_client = AsyncIOMotorClient(settings.MONGO_URI)
    test_db = test_client[TEST_DB_NAME]

    # Start every test from a known state
    await test_db.books.delete_many({})
    await test_db.changes.delete_many({})

    books = [
        {
            "_id": ObjectId(),
            "title": "Poetry Book",
            "category": "Poetry",
            "price_incl": 15.0,
            "rating": 2,
            "num_reviews": 10,
            "crawled_at": datetime(2026, 1, 1),
        },
        {
            "_id": ObjectId(),
            "title": "Science Book",
            "category": "Science",
            "price_incl": 45.0,
            "rating": 5,
            "num_reviews": 25,
            "crawled_at": datetime(2026, 1, 2),
        },
        {
            "_id": ObjectId(),
            "title": "History Book",
            "category": "History",
            "price_incl": 80.0,
            "rating": 3,
            "num_reviews": 5,
            "crawled_at": datetime(2026, 1, 3),
        },
    ]

    await test_db.books.insert_many(books)
    await test_db.changes.insert_one(
        {
            "book_id": books[0]["_id"],
            "type": 1,
            "updated_at": datetime(2026, 1, 4),
            "data": {},
        }
    )

    # Make the FastAPI endpoints use the test DB
    monkeypatch.setattr(api_main, "db", test_db)

    yield {
        "db": test_db,
        "books": books,
    }

    # Cleanup only the dedicated test DB
    await test_db.books.delete_many({})
    await test_db.changes.delete_many({})

    test_client.close()

@pytest_asyncio.fixture
async def client(seeded_test_db, test_cache_client):
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac


@pytest_asyncio.fixture
def valid_headers():
    return {"API-KEY": settings.API_KEY}

@pytest_asyncio.fixture
async def test_cache_client(monkeypatch):
    redis_client = Redis.from_url(
        settings.REDIS_URI,
        decode_responses=True,
    )

    monkeypatch.setattr(
        cache_module,
        "cache_client",
        redis_client,

    )

    try:
        yield redis_client
    finally:
        await redis_client.aclose()

@pytest.mark.asyncio
async def test_get_books_no_auth(client):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/books")
        assert resp.status_code == 401
        assert "detail" in resp.json()


@pytest.mark.asyncio
async def test_get_books_with_auth(client, valid_headers):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/books", headers=valid_headers)
        assert resp.status_code == 200
        data = resp.json()

        assert "books" in data
        assert isinstance(data["books"], list)
        assert "total_count" in data
        assert "page" in data


@pytest.mark.asyncio
async def test_filter_books_by_category(client, valid_headers):
    resp = await client.get("/books", headers=valid_headers, params={"category": "poetry"})
    print("--------------------Response--------------------")
    print(resp)
    assert resp.status_code == 200
    data = resp.json()
    assert data["total_count"] == 1
    assert len(data["books"]) == 1
    book = data["books"][0]
    assert book["title"] == "Poetry Book"
    assert book["category"] == "Poetry"

@pytest.mark.asyncio
async def test_filter_books_by_price_range(client, valid_headers):
    resp = await client.get(
        "/books", headers=valid_headers, params={"min_price": 10, "max_price": 50}
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["total_count"] == 2
    assert len(data["books"]) == 2
    titles = {book["title"] for book in data["books"]}
    assert titles == {"Poetry Book", "Science Book"}
    for book in data["books"]:
        assert 10 <= book["price_incl"] <= 50


@pytest.mark.asyncio
async def test_sort_books_by_rating(client, valid_headers):
    resp = await client.get("/books", headers=valid_headers, params={"sort_by": "rating"})
    assert resp.status_code == 200
    data = resp.json()
    assert data["total_count"] == 3
    assert len(data["books"]) == 3
    ratings = [book["rating"] for book in data["books"]]
    titles = [book["title"] for book in data["books"]]   
    assert ratings == [2, 3, 5]
    assert titles == [
        "Poetry Book",
        "History Book",
        "Science Book",
    ]

@pytest.mark.asyncio
async def test_sort_books_by_rating_descending(client, valid_headers):
    resp = await client.get("/books", headers=valid_headers, params={"sort_by": "rating", "sort_order": "desc"})
    assert resp.status_code == 200
    data = resp.json()
    ratings = [book["rating"] for book in data["books"]]
    titles = [book["title"] for book in data["books"]]   
    assert ratings == [5, 3, 2]
    assert titles == [
        "Science Book",
        "History Book",
        "Poetry Book",
    ]

@pytest.mark.asyncio
async def test_invalid_sort_order(client, valid_headers):
    resp = await client.get("/books", headers=valid_headers, params={"sort_by": "rating", "sort_order": "sideways"})
    assert resp.status_code == 422      
   
@pytest.mark.asyncio
async def test_get_book_by_id(client, valid_headers, seeded_test_db):

    known_book = seeded_test_db["books"][0]
    book_id = str(known_book["_id"])

    detail_resp = await client.get(f"/books/{book_id}", headers=valid_headers)
    assert detail_resp.status_code == 200

    data = detail_resp.json()
    assert data["_id"] == book_id
    assert data["title"] == "Poetry Book"
    assert data["category"] == "Poetry"
    assert data["price_incl"] == 15.0
    assert data["rating"] == 2

@pytest.mark.asyncio
async def test_get_book_with_invalid_id(client, valid_headers):
    book_id = "not-a-valid-object-id"
    resp = await client.get(f"/books/{book_id}", headers=valid_headers)
    assert resp.status_code == 400
    assert resp.json()["detail"] == "invalid id"

@pytest.mark.asyncio
async def test_get_book_with_nonexistent_id(client, valid_headers):
    missing_book_id = str(ObjectId())
    resp = await client.get(f"/books/{missing_book_id}", headers=valid_headers)
    assert resp.status_code == 404
    assert resp.json()["detail"] == "not found"

@pytest.mark.asyncio
async def test_get_changes(client, valid_headers):
    resp = await client.get("/changes", headers=valid_headers)
    assert resp.status_code == 200
    data = resp.json()
    assert isinstance(data, dict)
    assert "total_count" in data
    assert "page" in data
    assert "changes" in data
    assert isinstance(data["changes"], list)
    
    if data["changes"]:
        first_change = data["changes"][0]
        assert "type" in first_change
        assert "book_id" in first_change


@pytest.mark.asyncio
async def test_rate_limiting(client, valid_headers, reset_rate_limiter):
    for _ in range(100):
        resp = await client.get("/books", headers=valid_headers)
        assert resp.status_code == 200

    resp = await client.get("/books", headers=valid_headers)
    assert resp.status_code == 429

@pytest.fixture
def reset_rate_limiter():
    limiter.reset()

    yield

    limiter.reset()

@pytest.mark.asyncio
@pytest.mark.parametrize("params", [{"page": 0}, {"page": -1}, {"page_size": 0}, {"page_size": 101}])
async def test_invalid_pagination(client, valid_headers, params):
    resp = await client.get("/books", headers=valid_headers, params=params)
    assert resp.status_code == 422

@pytest.mark.asyncio
async def test_pagination_boundaries(client, valid_headers):
    resp = await client.get("/books", headers=valid_headers, params={"page": 1, "page_size": 1})
    assert resp.status_code == 200
    data = resp.json()
    assert data["page"] == 1
    assert len(data["books"]) == 1

@pytest.mark.asyncio
@pytest.mark.parametrize(
    "params",
    [
        {"page": 0},
        {"page": -1},
        {"page_size": 0},
        {"page_size": 101},
    ],
)
async def test_invalid_changes_pagination(client, valid_headers, params):
    resp = await client.get("/changes", headers=valid_headers, params=params)
    assert resp.status_code == 422

@pytest.mark.asyncio
async def test_changes_pagination_boundary(client, valid_headers):
    resp = await client.get(
        "/changes",
        headers=valid_headers,
        params={"page": 1, "page_size": 1},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["page"] == 1
    assert data["total_count"] == 1
    assert len(data["changes"]) == 1

@pytest.mark.asyncio
async def test_response_contains_request_id(client, valid_headers):
    resp = await client.get("/books", headers=valid_headers)
    assert resp.status_code == 200
    assert "X-Request-ID" in resp.headers

@pytest.mark.asyncio
async def test_existing_request_id_is_preserved(client, valid_headers):
    headers = {
        **valid_headers,
        "X-Request-ID": "test-request-123",
    }
    resp = await client.get("/books", headers=headers)
    assert resp.headers["X-Request-ID"] == "test-request-123"

@pytest.mark.asyncio
async def test_request_logs_structured_json(client, valid_headers):
    with patch.object(request_logger, "info") as mock_info:
        resp = await client.get("/books", headers=valid_headers)

    assert resp.status_code == 200
    mock_info.assert_called_once()

    raw_message = mock_info.call_args[0][0]
    log_data = json.loads(raw_message)

    assert log_data["event"] == "http_request"
    assert log_data["method"] == "GET"
    assert log_data["path"] == "/books"
    assert log_data["status_code"] == 200
    assert log_data["duration_ms"] >= 0
    assert log_data["request_id"] == resp.headers["X-Request-ID"]

@pytest.mark.asyncio
async def test_failed_request_logs_error_and_reraises(client, valid_headers):
    def boom(*args, **kwargs):
        raise RuntimeError("simulated database failure")

    with patch.object(api_main, "db") as mock_db, patch.object(request_logger, "error") as mock_error:
        mock_db.books.find.side_effect = boom
        with pytest.raises(RuntimeError, match="simulated database failure"):
            await client.get("/books", headers=valid_headers)

    mock_error.assert_called_once()
    raw_message = mock_error.call_args[0][0]
    error_data = json.loads(raw_message)

    assert error_data["event"] == "http_request_failed"
    assert error_data["method"] == "GET"
    assert error_data["path"] == "/books"
    assert error_data["status_code"] == 500
    assert error_data["duration_ms"] >= 0
    assert "request_id" in error_data
    assert error_data["error_type"] == "RuntimeError"

@pytest.mark.asyncio
async def test_metrics_endpoint_exposes_prometheus_metrics(
    client, valid_headers
):
    await client.get("/books", headers=valid_headers)
    resp = await client.get("/metrics")
    assert resp.status_code == 200
    assert "http_requests_total" in resp.text
    assert "http_request_duration_seconds" in resp.text

@pytest.mark.asyncio
async def test_metrics_increment_on_success_and_error(
    client, valid_headers
):
    success_labels = {
        "method": "GET",
        "path": "/books",
        "status_code": "200",
    }
    error_labels = {
        "method": "GET",
        "path": "/books",
        "status_code": "401",
    }

    before_ok = (
        REGISTRY.get_sample_value("http_requests_total", success_labels)
        or 0.0
    )
    before_err = (
        REGISTRY.get_sample_value("http_errors_total", error_labels)
        or 0.0
    )

    ok_resp = await client.get("/books", headers=valid_headers)
    assert ok_resp.status_code == 200

    err_resp = await client.get("/books")
    assert err_resp.status_code == 401

    after_ok = REGISTRY.get_sample_value(
        "http_requests_total", success_labels
    )
    after_err = REGISTRY.get_sample_value(
        "http_errors_total", error_labels
    )

    assert after_ok == before_ok + 1.0
    assert after_err == before_err + 1.0

    metrics_resp = await client.get("/metrics")
    assert 'path="/books",status_code="200"' in metrics_resp.text
    assert 'path="/books",status_code="401"' in metrics_resp.text

@pytest.mark.asyncio
async def test_cache_miss_populates_redis(
    client, valid_headers, seeded_test_db, test_cache_client,
):
    known_book = seeded_test_db["books"][0]
    book_id = str(known_book["_id"])
    cache_key = cache_module.book_cache_key(book_id)

    await test_cache_client.delete(cache_key)
    try:
        assert await test_cache_client.exists(cache_key) == 0
        detail_resp = await client.get(f"/books/{book_id}", headers=valid_headers)
        assert detail_resp.status_code == 200
        cached_value = await test_cache_client.get(cache_key)
        assert cached_value is not None
        assert json.loads(cached_value) == detail_resp.json()
        ttl = await test_cache_client.ttl(cache_key)
        assert 0 < ttl <= settings.CACHE_TTL_SECONDS

    finally:
        await test_cache_client.delete(cache_key)

@pytest.mark.asyncio
async def test_cache_hit_skips_mongodb(
    client, valid_headers, seeded_test_db, test_cache_client, monkeypatch
):
    known_book = seeded_test_db["books"][0]
    book_id = str(known_book["_id"])
    cache_key = cache_module.book_cache_key(book_id)
    await test_cache_client.delete(cache_key)

    try:
        assert await test_cache_client.exists(cache_key) == 0
        first_resp = await client.get(f"/books/{book_id}", headers=valid_headers)
        assert first_resp.status_code == 200
        mock_find_one = AsyncMock(
            side_effect=RuntimeError("MongoDB should not be called")
        )
        mock_db = SimpleNamespace(
            books=SimpleNamespace(find_one=mock_find_one)
        )
        monkeypatch.setattr(api_main, "db", mock_db)
        second_resp = await client.get(f"/books/{book_id}", headers=valid_headers)
        assert second_resp.status_code == 200
        assert second_resp.json() == first_resp.json()
        mock_find_one.assert_not_called()

    finally:
        await test_cache_client.delete(cache_key)

@pytest.mark.asyncio
async def test_cache_failure_falls_back_to_mongodb(
    client, valid_headers, seeded_test_db, test_cache_client, monkeypatch
):
    known_book = seeded_test_db["books"][0]
    book_id = str(known_book["_id"])

    mock_get = AsyncMock(
        side_effect=RedisConnectionError("Redis unavailable")
    )
    mock_set = AsyncMock(
        side_effect=RedisConnectionError("Redis Unavailable")
    )
    monkeypatch.setattr(test_cache_client, "get", mock_get)
    monkeypatch.setattr(test_cache_client, "set", mock_set)

    resp = await client.get(f"/books/{book_id}", headers=valid_headers)
    assert resp.status_code == 200

    data = resp.json()
    assert data["_id"] == book_id
    assert data["title"] == known_book["title"]
    assert data["category"] == known_book["category"]
    assert data["price_incl"] == known_book["price_incl"]
    mock_get.assert_awaited_once()
    mock_set.assert_awaited_once()

@pytest.mark.asyncio
async def test_cache_operation_metrics(monkeypatch):
    outcomes = (
        "hit",
        "miss",
        "read_error",
        "write_error",
        "invalidation_success",
        "invalidation_error",
    )
    before = {
        outcome: REGISTRY.get_sample_value(
            "book_cache_operations_total", {"outcome": outcome}
        ) or 0
        for outcome in outcomes
    }

    mock_get = AsyncMock(
        side_effect=[
            None,
            json.dumps({"title": "Cached book"}),
            RedisConnectionError("Redis unavailable"),
            "{invalid json",
        ]
    )
    mock_set = AsyncMock(
        side_effect=RedisConnectionError("Redis unavailable")
    )
    mock_delete = AsyncMock(
        side_effect=[1, RedisConnectionError("Redis unavailable")]
    )
    monkeypatch.setattr(
        cache_module,
        "cache_client",
        SimpleNamespace(get=mock_get, set=mock_set, delete=mock_delete),
    )

    assert await cache_module.get_cached_book("book-1") is None
    assert await cache_module.get_cached_book("book-1") == {
        "title": "Cached book"
    }
    assert await cache_module.get_cached_book("book-1") is None
    assert await cache_module.get_cached_book("book-1") is None
    await cache_module.cache_book("book-1", {"title": "Book"})
    assert await cache_module.invalidate_cached_book("book-1")
    assert not await cache_module.invalidate_cached_book("book-1")

    expected_increments = {
        "hit": 1,
        "miss": 1,
        "read_error": 2,
        "write_error": 1,
        "invalidation_success": 1,
        "invalidation_error": 1,
    }
    for outcome, increment in expected_increments.items():
        assert REGISTRY.get_sample_value(
            "book_cache_operations_total", {"outcome": outcome}
        ) == before[outcome] + increment

    assert mock_get.await_count == 4
    mock_set.assert_awaited_once()
    assert mock_delete.await_count == 2

@pytest.mark.asyncio
async def test_invalidate_cached_book(
    test_cache_client,
    seeded_test_db,
):
    known_book = seeded_test_db["books"][0]
    book_id = str(known_book["_id"])
    cache_key = cache_module.book_cache_key(book_id)
    try:
        await test_cache_client.set(
            cache_key, json.dumps(known_book, default=str), ex=settings.CACHE_TTL_SECONDS
        )
        assert await test_cache_client.exists(cache_key) == 1
        assert await cache_module.invalidate_cached_book(book_id, test_cache_client)
        assert await test_cache_client.exists(cache_key) == 0
        
    finally:
        await test_cache_client.delete(cache_key)

@pytest.mark.asyncio
async def test_invalidate_nonexistent_cache_key(
    test_cache_client,
    seeded_test_db,
):
    known_book = seeded_test_db["books"][0]
    book_id = str(known_book["_id"])
    cache_key = cache_module.book_cache_key(book_id)
    try:
        await test_cache_client.delete(cache_key)
        assert await test_cache_client.exists(cache_key) == 0
        assert await cache_module.invalidate_cached_book(book_id, test_cache_client)
        assert await test_cache_client.exists(cache_key) == 0

    finally:
        await test_cache_client.delete(cache_key)


@pytest.mark.asyncio
async def test_invalidate_cache_failure(
    test_cache_client,
    seeded_test_db,
    monkeypatch,
):
    known_book = seeded_test_db["books"][0]
    book_id = str(known_book["_id"])

    mock_delete = AsyncMock(
    side_effect=RedisConnectionError("Redis unavailable")
    )
    monkeypatch.setattr(test_cache_client, "delete", mock_delete)
    assert not await cache_module.invalidate_cached_book(book_id, test_cache_client)
    mock_delete.assert_awaited_once_with(
        cache_module.book_cache_key(book_id)
    )

@pytest.mark.asyncio
async def test_update_book_and_record_change_success(
    seeded_test_db,
    test_cache_client,
):
    db = seeded_test_db["db"]
    known_book = seeded_test_db["books"][0]
    book_id = known_book["_id"]
    cache_key = cache_module.book_cache_key(book_id)
    parsed = {
        "price_incl": 25.0,
        "content_hash": "updated_hash",
    }

    change_document = {
        "_id": ObjectId(),
        "type": 2,
        "book_id": book_id,
        "updated_at": datetime.now(),
        "changes": {
            "previous_price_incl": known_book["price_incl"],
            "current_price_incl": 25.0,
        },
    }
    logger = Mock()

    try:
        await test_cache_client.set(
            cache_key, json.dumps(known_book, default=str), ex=settings.CACHE_TTL_SECONDS
        )
        assert await test_cache_client.exists(cache_key) == 1

        assert await update_book_and_record_change(
            db, book_id, parsed, change_document, test_cache_client, logger
        )

        updated_book = await db.books.find_one({"_id": book_id})
        assert updated_book["price_incl"] == parsed["price_incl"]
        assert updated_book["price_incl"] != known_book["price_incl"]
        assert updated_book["content_hash"] == parsed["content_hash"]
        assert updated_book["content_hash"] != known_book.get("content_hash")

        recorded_change = await db.changes.find_one(
            {"_id": change_document["_id"]}
        )
        assert recorded_change is not None
        assert recorded_change["type"] == change_document["type"]
        assert recorded_change["book_id"] == book_id
        assert recorded_change["changes"] == change_document["changes"]

        assert await test_cache_client.exists(cache_key) == 0
        logger.warning.assert_not_called()

    finally:
        await test_cache_client.delete(cache_key)

@pytest.mark.asyncio
async def test_update_book_rolls_back_on_change_insert_failure(
    seeded_test_db, test_cache_client
):
    db = seeded_test_db["db"]
    known_book = seeded_test_db["books"][0]
    book_id = str(known_book["_id"])
    cache_key = cache_module.book_cache_key(book_id)
    parsed = {
        "price_incl": 25.0,
        "content_hash": "rollback_hash",
    }
    original_change = await db.changes.find_one({"book_id": known_book["_id"]})
    assert original_change is not None
    change_document = {
        **original_change,
        "type": 2,
        "updated_at": datetime.now(),
        "changes": {
            "previous_price_incl": known_book["price_incl"],
            "current_price_incl": parsed["price_incl"],
        },
    }
    logger = Mock()
    original_cache_value = json.dumps(known_book, default=str)

    try:
        await test_cache_client.set(
            cache_key, original_cache_value, ex=settings.CACHE_TTL_SECONDS
        )
        assert await test_cache_client.exists(cache_key) == 1

        with pytest.raises(DuplicateKeyError):
            await update_book_and_record_change(
                db,
                book_id,
                parsed,
                change_document,
                test_cache_client,
                logger,
            )

        stored_book = await db.books.find_one({"_id": known_book["_id"]})
        assert stored_book["price_incl"] == known_book["price_incl"]
        assert stored_book.get("content_hash") == known_book.get("content_hash")

        stored_change = await db.changes.find_one({"_id": original_change["_id"]})
        assert stored_change == original_change

        assert await test_cache_client.get(cache_key) == original_cache_value
        logger.warning.assert_not_called()
    finally:
        await test_cache_client.delete(cache_key)

@pytest.mark.asyncio
async def test_update_nonexistent_book(
    seeded_test_db, test_cache_client
):
    db = seeded_test_db["db"]
    nonexistent_id = ObjectId()
    book_id = str(nonexistent_id)
    cache_key = cache_module.book_cache_key(book_id)
    parsed = {
        "price_incl": 25.0,
        "content_hash": "nonexistent_hash",
    }
    change_document = {
        "_id": ObjectId(),
        "type": 2,
        "book_id": nonexistent_id,
        "updated_at": datetime.now(),
        "changes": {
            "previous_price_incl": 15.0,
            "current_price_incl": parsed["price_incl"],
        },
    }
    logger = Mock()
    original_cache_value = json.dumps(
        {"_id": book_id, "stale": True}
    )
    initial_book_count = await db.books.count_documents({})
    initial_change_count = await db.changes.count_documents({})

    try:
        assert await db.books.find_one({"_id": nonexistent_id}) is None
        await test_cache_client.set(
            cache_key, original_cache_value, ex=settings.CACHE_TTL_SECONDS
        )
        assert await test_cache_client.exists(cache_key) == 1

        assert not await update_book_and_record_change(
            db,
            book_id,
            parsed,
            change_document,
            test_cache_client,
            logger,
        )

        assert await db.books.find_one({"_id": nonexistent_id}) is None
        assert await db.books.count_documents({}) == initial_book_count
        assert await db.changes.count_documents({}) == initial_change_count
        assert await db.changes.find_one({"_id": change_document["_id"]}) is None
        assert await test_cache_client.get(cache_key) == original_cache_value
        logger.warning.assert_not_called()
    finally:
        await test_cache_client.delete(cache_key)

@pytest.mark.asyncio
async def test_book_update_survives_cache_invalidation_failure(
    seeded_test_db, test_cache_client, monkeypatch
):
    db = seeded_test_db["db"]
    known_book = seeded_test_db["books"][0]
    book_id = str(known_book["_id"])
    cache_key = cache_module.book_cache_key(book_id)
    parsed = {
        "price_incl": 26.0,
        "content_hash": "cache_invalidation_failure_hash",
    }
    change_document = {
        "_id": ObjectId(),
        "type": 2,
        "book_id": known_book["_id"],
        "updated_at": datetime.now(),
        "changes": {
            "previous_price_incl": known_book["price_incl"],
            "current_price_incl": parsed["price_incl"],
        },
    }
    logger = Mock()
    original_cache_value = json.dumps(known_book, default=str)

    try:
        await test_cache_client.set(
            cache_key, original_cache_value, ex=settings.CACHE_TTL_SECONDS
        )
        assert await test_cache_client.exists(cache_key) == 1

        with monkeypatch.context() as patch_context:
            mock_delete = AsyncMock(
                side_effect=RedisConnectionError("Redis unavailable")
            )
            patch_context.setattr(test_cache_client, "delete", mock_delete)

            assert await update_book_and_record_change(
                db,
                book_id,
                parsed,
                change_document,
                test_cache_client,
                logger,
            )
            mock_delete.assert_awaited_once_with(cache_key)
            logger.warning.assert_called_once_with(
                f"Cache invalidation failed for book {book_id}"
            )

        updated_book = await db.books.find_one({"_id": known_book["_id"]})
        assert updated_book["price_incl"] == parsed["price_incl"]
        assert updated_book["content_hash"] == parsed["content_hash"]

        recorded_change = await db.changes.find_one(
            {"_id": change_document["_id"]}
        )
        assert recorded_change is not None
        assert recorded_change["book_id"] == known_book["_id"]
        assert recorded_change["changes"] == change_document["changes"]

        assert await test_cache_client.get(cache_key) == original_cache_value
    finally:
        await test_cache_client.delete(cache_key)

@pytest.mark.asyncio
async def test_rate_limiting_survives_redis_failure(
    client, valid_headers, monkeypatch
):
    limiter.reset()
    limiter._fallback_storage.reset()
    limiter._storage_dead = False
    limiter._Limiter__check_backend_count = 0
    limiter._Limiter__last_check_backend = 0.0

    try:
        with monkeypatch.context() as patch_context:
            mock_incr = Mock(
                side_effect=RedisConnectionError("Redis unavailable")
            )
            mock_check = Mock(return_value=False)
            patch_context.setattr(limiter._storage, "incr", mock_incr)
            patch_context.setattr(limiter._storage, "check", mock_check)

            for _ in range(100):
                response = await client.get("/books", headers=valid_headers)
                assert response.status_code == 200

            response = await client.get("/books", headers=valid_headers)
            assert response.status_code == 429

            mock_incr.assert_called()
            mock_check.assert_called()
    finally:
        limiter.reset()
        limiter._fallback_storage.reset()
        limiter._storage_dead = False
        limiter._Limiter__check_backend_count = 0
        limiter._Limiter__last_check_backend = 0.0

@pytest.mark.asyncio
async def test_book_detail_survives_redis_outage(
    client, valid_headers, seeded_test_db,
    test_cache_client, monkeypatch
):
    limiter.reset()
    limiter._fallback_storage.reset()
    limiter._storage_dead = False
    limiter._Limiter__check_backend_count = 0
    limiter._Limiter__last_check_backend = 0.0

    known_book = seeded_test_db["books"][0]
    book_id = str(known_book["_id"])
    expected_book = {
        key: value
        for key, value in known_book.items()
        if key not in {"_id", "crawled_at", "raw_html", "content_hash"}
    }
    expected_book["_id"] = book_id

    try:
        with monkeypatch.context() as patch_context:
            mock_get = AsyncMock(
                side_effect=RedisConnectionError("Redis unavailable")
            )
            mock_set = AsyncMock(
                side_effect=RedisConnectionError("Redis unavailable")
            )
            mock_incr = Mock(
                side_effect=RedisConnectionError("Redis unavailable")
            )
            mock_check = Mock(return_value=False)
            patch_context.setattr(test_cache_client, "get", mock_get)
            patch_context.setattr(test_cache_client, "set", mock_set)
            patch_context.setattr(limiter._storage, "incr", mock_incr)
            patch_context.setattr(limiter._storage, "check", mock_check)

            first_response = await client.get(
                f"/books/{book_id}", headers=valid_headers
            )
            assert first_response.status_code == 200
            assert limiter._storage_dead

            response = await client.get(
                f"/books/{book_id}", headers=valid_headers
            )
            assert response.status_code == 200
            assert response.json() == expected_book
            assert limiter._storage_dead

            assert mock_get.await_count == 2
            assert mock_set.await_count == 2
            mock_incr.assert_called()
            mock_check.assert_called()
    finally:
        limiter.reset()
        limiter._fallback_storage.reset()
        limiter._storage_dead = False
        limiter._Limiter__check_backend_count = 0
        limiter._Limiter__last_check_backend = 0.0

@pytest.mark.asyncio
async def test_cache_metrics_exposed(client, monkeypatch):
    outcome_labels = {"outcome": "miss"}
    initial_count = REGISTRY.get_sample_value(
        "book_cache_operations_total", outcome_labels
    ) or 0
    mock_get = AsyncMock(return_value=None)
    monkeypatch.setattr(cache_module.cache_client, "get", mock_get)

    assert await cache_module.get_cached_book("metrics-test") is None
    mock_get.assert_awaited_once_with(
        cache_module.book_cache_key("metrics-test")
    )

    response = await client.get("/metrics")
    assert response.status_code == 200

    miss_sample = next(
        (
            sample
            for family in text_string_to_metric_families(response.text)
            for sample in family.samples
            if sample.name == "book_cache_operations_total"
            and sample.labels == outcome_labels
        ),
        None,
    )
    assert miss_sample is not None
    assert miss_sample.value == initial_count + 1