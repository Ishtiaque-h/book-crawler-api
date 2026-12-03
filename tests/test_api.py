import json
from prometheus_client import REGISTRY
import asyncio, sys, pytest, pytest_asyncio
from types import SimpleNamespace
from unittest.mock import patch
from httpx import AsyncClient, ASGITransport
from utils.settings import settings
from api.main import app, limiter, request_logger
from datetime import datetime
from bson import ObjectId
from motor.motor_asyncio import AsyncIOMotorClient
import api.main as api_main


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
async def client(seeded_test_db):
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac


@pytest_asyncio.fixture
def valid_headers():
    return {"API-KEY": settings.API_KEY}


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