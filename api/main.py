import json
import logging
import time
import uuid
from typing import Optional
from fastapi import FastAPI, HTTPException, Depends, Request, Response, Security, Query
from fastapi.security.api_key import APIKeyHeader
from fastapi.openapi.models import APIKey
from fastapi.openapi.utils import get_openapi
from slowapi import Limiter
from slowapi.util import get_remote_address
from slowapi.middleware import SlowAPIMiddleware
from motor.motor_asyncio import AsyncIOMotorClient
from bson import ObjectId
from utils.settings import settings
from utils.auth import check_api_key
from models.params import QueryParams
from models.constants import Change_Status
from prometheus_client import Counter, Histogram, CONTENT_TYPE_LATEST, generate_latest
from utils.cache import get_cached_book, cache_book


limiter = Limiter(
    key_func=get_remote_address,
    storage_uri=settings.REDIS_URI,
    in_memory_fallback_enabled=True,
)
rate_limit = f"{settings.LIMITER_FREQUENCY}/{settings.LIMITER_TIMING}"

app = FastAPI()
app.state.limiter = limiter
app.add_middleware(SlowAPIMiddleware)

API_KEY_NAME = settings.API_KEY_NAME
api_key_header = APIKeyHeader(name=API_KEY_NAME, auto_error=False)

mongo_client = AsyncIOMotorClient(settings.MONGO_URI)
db = mongo_client[settings.MONGO_DB]


@app.get("/books")
@limiter.limit(rate_limit)
async def get_books(
    request: Request,
    params: QueryParams = Depends(),
    authorized: bool = Security(check_api_key)):
    
    final_query = {}
    if params.category:
        final_query["category"] = {"$regex": params.category, "$options": "i"}
    if params.min_price is not None or params.max_price is not None:
        final_query["price_incl"] = {}
        if params.min_price is not None:
            final_query["price_incl"]["$gte"] = params.min_price
        if params.max_price is not None:
            final_query["price_incl"]["$lte"] = params.max_price
    if params.rating is not None:
        final_query["rating"] = params.rating
        
    sort = []
    if params.sort_by:
        sort_direction = -1 if params.sort_order == "desc" else 1

        if params.sort_by == "rating":
            sort = [("rating", sort_direction)]
        elif params.sort_by == "price":
            sort = [("price_incl", sort_direction)]
        elif params.sort_by == "reviews":
            sort = [("num_reviews", sort_direction)]
        
    skip = (params.page - 1) * params.page_size
    projection = {"raw_html": 0, "crawled_at": 0, "content_hash": 0}
    
    cursor = db.books.find(final_query, projection=projection).skip(skip).limit(params.page_size)
    
    if len(sort)!=0:
        cursor = cursor.sort(sort)
    else:
        cursor = cursor.sort("crawled_at", -1)
        
    books = await cursor.to_list(length=params.page_size)
    
    for book in books:
        book["_id"] = str(book["_id"])
    
    total_count = await db.books.count_documents(final_query)
    
    return {"total_count": total_count, "page": params.page, "books": books}



@app.get("/books/{book_id}")
@limiter.limit(rate_limit)
async def get_single_book(
    request: Request,
    book_id: str,
    authorized: bool = Security(check_api_key)):
    
    if not ObjectId.is_valid(book_id):
        raise HTTPException(status_code=400, detail="invalid id")

    cached_book = await get_cached_book(book_id)

    if cached_book is not None:
        return cached_book
    
    projection = {"raw_html": 0, "crawled_at": 0, "content_hash": 0}
    
    book = await db.books.find_one({"_id": ObjectId(book_id)}, projection=projection)
    
    if not book:
        raise HTTPException(status_code=404, detail="not found")

    book["_id"] = str(book["_id"])

    await cache_book(book_id, book)
    
    return book


@app.get("/changes")
@limiter.limit(rate_limit)
async def get_changes(
    request: Request,
    page:int = Query(default=1,ge=1),
    page_size:int = Query(default=20, ge=1, le=100),
    authorized: bool = Security(check_api_key)):
    
    skip = (page - 1) * page_size
    
    cursor = db.changes.find({}, projection={"_id":0, "data": 0}).sort("updated_at", -1).skip(skip).limit(page_size)
        
    changes = await cursor.to_list(length=page_size)
    
    for change in changes:
        change["book_id"] = str(change["book_id"])
        change["type"] = str(Change_Status[change["type"]])
    
    total_count = await db.changes.count_documents({})
    
    return {"total_count": total_count, "page": page, "changes": changes}

def custom_openapi():
    if app.openapi_schema:
        return app.openapi_schema
    openapi_schema = get_openapi(
        title="Book Crawler API",
        version="1.0.0",
        description="Book Crawler API with rate limiting and API key auth",
        routes=app.routes,
    )
    openapi_schema["components"]["securitySchemes"] = {
        "APIKeyHeader": {
            "type": "apiKey",
            "in": "header",
            "name": API_KEY_NAME,
        }
    }
    for path in openapi_schema["paths"].values():
        for method in path.values():
            method["security"] = [{"APIKeyHeader": []}]
    app.openapi_schema = openapi_schema
    return app.openapi_schema

app.openapi = custom_openapi

REQUEST_COUNT = Counter(
    "http_requests_total",
    "Total HTTP requests",
    ["method", "path", "status_code"],
)

REQUEST_LATENCY = Histogram(
    "http_request_duration_seconds",
    "HTTP request latency",
    ["method", "path"],
)

HTTP_ERRORS = Counter(
    "http_errors_total",
    "Total HTTP error responses",
    ["method", "path", "status_code"],
)

request_logger = logging.getLogger("api.request")
if not request_logger.handlers:
    handler = logging.StreamHandler()
    request_logger.addHandler(handler)

request_logger.setLevel(logging.INFO)

@app.middleware("http")
async def log_requests(request: Request, call_next):
    request_id = (
        request.headers.get("X-Request-ID")
        or str(uuid.uuid4())
    )

    start = time.perf_counter()

    try:
        response = await call_next(request)
        route = request.scope.get("route")
        metric_path = getattr(route, "path", "unmatched")
        duration_seconds = time.perf_counter() - start
        duration_ms = round(duration_seconds * 1000, 2)

        REQUEST_COUNT.labels(
            method=request.method,
            path=metric_path,
            status_code=response.status_code,
        ).inc()

        REQUEST_LATENCY.labels(
            method=request.method,
            path=metric_path,
        ).observe(duration_seconds)

        if response.status_code >= 400:
            HTTP_ERRORS.labels(
                method=request.method,
                path=metric_path,
                status_code=response.status_code,
            ).inc()

        log_data = {
            "event": "http_request",
            "request_id": request_id,
            "method": request.method,
            "path": request.url.path,
            "status_code": response.status_code,
            "duration_ms": duration_ms
        }
        request_logger.info(json.dumps(log_data))
        response.headers["X-Request-ID"] = request_id
        return response

    except Exception as e:
        route = request.scope.get("route")
        metric_path = getattr(route, "path", "unmatched")
        duration_seconds = time.perf_counter() - start
        duration_ms = round(duration_seconds * 1000, 2)

        REQUEST_COUNT.labels(
            method=request.method,
            path=metric_path,
            status_code="500",
        ).inc()

        REQUEST_LATENCY.labels(
            method=request.method,
            path=metric_path,
        ).observe(duration_seconds)

        HTTP_ERRORS.labels(
            method=request.method,
            path=metric_path,
            status_code="500",
        ).inc()

        error_data = {
            "event": "http_request_failed",
            "request_id": request_id,
            "method": request.method,
            "path": request.url.path,
            "status_code": 500,
            "duration_ms": duration_ms,
            "error_type": type(e).__name__
        }
        request_logger.error(json.dumps(error_data))
        raise

@app.get("/metrics", include_in_schema=False)
async def metrics():
    return Response(
        content=generate_latest(),
        media_type=CONTENT_TYPE_LATEST,
    )
