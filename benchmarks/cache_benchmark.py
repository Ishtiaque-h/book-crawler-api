import sys
import time
import math
import statistics

import httpx
from redis import Redis

from utils.settings import settings
from utils.cache import book_cache_key

from prometheus_client.parser import text_string_to_metric_families

def measure_request(client, endpoint):
    start = time.perf_counter()

    response = client.get(endpoint)

    end = time.perf_counter()

    if response.status_code != 200:
        raise RuntimeError(f"Request failed: {response.status_code}")
    return (end - start) * 1000

def benchmark(client, redis_client, book_id, iterations):
    endpoint = f"books/{book_id}"
    cache_key = book_cache_key(book_id)
    miss_latencies = []
    hit_latencies = []

    for _ in range(iterations):
        
        # force a chache miss
        redis_client.delete(cache_key)
        
        miss_latency = measure_request(client, endpoint)
        miss_latencies.append(miss_latency)
        
        # The previous request populated the cache
        hit_latency = measure_request(client, endpoint)
        hit_latencies.append(hit_latency)

    return miss_latencies, hit_latencies

def calculate_statistics(latencies):
    ordered = sorted(latencies)
    p95_index = math.ceil(0.95 * len(latencies)) - 1

    return {
        "mean": statistics.mean(latencies),
        "p50": statistics.median(latencies),
        "p95": ordered[p95_index],
    }

def percentage_reduction(miss, hit):
    return ((miss - hit) / miss) * 100

def get_cache_metrics(client):
    response = client.get("/metrics")
    response.raise_for_status()

    return {
        sample.labels["outcome"]: int(sample.value)
        for family in text_string_to_metric_families(response.text)
        for sample in family.samples
        if sample.name == "book_cache_operations_total"
    }

def main(book_id, iterations=500):

    headers = {
        settings.API_KEY_NAME: settings.API_KEY
    }

    with (
        httpx.Client(
            base_url="http://localhost:8000", headers=headers, timeout=10.0
        ) as client,
        Redis.from_url(
            settings.REDIS_URI, decode_responses=True
        ) as redis_client
    ):

        redis_client.ping()

        # Warm-up
        benchmark(client, redis_client, book_id, 10)

        before = get_cache_metrics(client)

        # Actual benchmark
        misses, hits = benchmark(
            client, redis_client, book_id, iterations
        )

        after = get_cache_metrics(client)

        print("\nCache operation deltas:")

        for outcome in ("hit", "miss", "read_error", "write_error"):
            delta = after.get(outcome, 0) - before.get(outcome, 0)
            print(f"{outcome}: {delta}")

        miss_stats = calculate_statistics(misses)
        hit_stats = calculate_statistics(hits)

        print(f"\nRequests per scenario: {iterations}\n")

        for metric in ("mean", "p50", "p95"):
            miss = miss_stats[metric]
            hit = hit_stats[metric]
            reduction = percentage_reduction(miss, hit)

            print(
                f"{metric.upper():5s} | "
                f"Miss: {miss:.3f} ms | "
                f"Hit: {hit:.3f} ms | "
                f"Reduction: {reduction:.2f}%"
            )

if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("Usage: python -m benchmarks.cache_benchmark BOOK_ID")

    main(sys.argv[1])