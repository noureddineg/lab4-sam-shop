import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

URL = sys.argv[1]
TOTAL_REQUESTS = int(sys.argv[2])
CONCURRENCY = int(sys.argv[3])


def fetch(_):
    req = urllib.request.Request(URL, headers={"X-Admin-Key": "compose-admin-key"})
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            resp.read()
            return resp.status, (time.perf_counter() - t0) * 1000
    except Exception:
        return 0, (time.perf_counter() - t0) * 1000


start = time.perf_counter()
with ThreadPoolExecutor(max_workers=CONCURRENCY) as pool:
    results = list(pool.map(fetch, range(TOTAL_REQUESTS)))
elapsed = time.perf_counter() - start

ok = [lat for code, lat in results if code == 200]
errors = len(results) - len(ok)
ok.sort()
avg_ms = sum(ok) / len(ok) if ok else 0
p95_ms = ok[int(len(ok) * 0.95) - 1] if ok else 0
rps = len(ok) / elapsed if elapsed > 0 else 0

print(
    f"Requests={TOTAL_REQUESTS} Concurrency={CONCURRENCY} | "
    f"OK={len(ok)} Errors={errors} | "
    f"RPS={rps:.1f} | Avg={avg_ms:.1f}ms | P95={p95_ms:.1f}ms"
)