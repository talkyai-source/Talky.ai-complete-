"""Run with the backend venv and TEST_DATABASE_URL to compare local adapter modes."""
import asyncio
import os
from pathlib import Path
import statistics
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.core import postgres_adapter as adapter


class Probe(adapter.QueryBuilder):
    async def _execute_with_conn(self, conn):
        return await conn.fetchval("SELECT 1")


async def measure(enabled: bool, samples: int = 40):
    os.environ["PG_ADAPTER_REUSE_CONNECTIONS"] = str(enabled)
    elapsed, stalls = [], []
    loop = asyncio.get_running_loop()
    for _ in range(samples):
        await asyncio.sleep(0)
        tick = loop.create_future()
        loop.call_soon(lambda: tick.set_result(time.perf_counter()))
        start = time.perf_counter()
        if Probe(None, "probe")._run_sync() != 1:
            raise RuntimeError("Adapter probe did not return 1")
        elapsed.append((time.perf_counter() - start) * 1000)
        stalls.append(((await tick) - start) * 1000)
    p95 = statistics.quantiles(elapsed, n=100, method="inclusive")[94]
    print(f"reuse={enabled} n={samples} p50={statistics.median(elapsed):.2f}ms "
          f"p95={p95:.2f}ms max_loop_delay={max(stalls):.2f}ms")


if __name__ == "__main__":
    adapter._DATABASE_URL = os.environ["TEST_DATABASE_URL"]
    for mode in (False, True):
        asyncio.run(measure(mode))
