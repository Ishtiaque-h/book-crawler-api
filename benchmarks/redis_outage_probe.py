import sys
import time
import httpx

from utils.settings import settings
from benchmarks.cache_benchmark import get_cache_metrics


def main(book_id):
    headers = {settings.API_KEY_NAME: settings.API_KEY}

    with httpx.Client(
        base_url="http://localhost:8000",
        headers=headers,
        timeout=30.0,
    ) as client:

        before = get_cache_metrics(client)

        start = time.perf_counter()
        response = client.get(f"/books/{book_id}")
        duration = (time.perf_counter() - start) * 1000

        after = get_cache_metrics(client)

        print("Status:", response.status_code)
        print("Response:", response.json())
        print(f"Latency: {duration:.3f} ms")

        for outcome in (
            "hit", "miss", "read_error", "write_error"
        ):
            delta = (
                after.get(outcome, 0)
                - before.get(outcome, 0)
            )
            print(f"{outcome}: {delta}")


if __name__ == "__main__":
    main(sys.argv[1])