import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from app.main import ShortCache

WAIT = 5.0


def test_slow_query_for_one_key_does_not_hold_up_another():
    cache = ShortCache(ttl_seconds=60)
    started = threading.Event()
    release = threading.Event()

    def slow_stats():
        started.set()
        release.wait(WAIT)
        return "stats"

    with ThreadPoolExecutor(max_workers=2) as pool:
        slow = pool.submit(cache.get, "stats", slow_stats)
        assert started.wait(WAIT)
        other = pool.submit(cache.get, "stakers:10", lambda: "stakers")
        try:
            # Before the fix this waited for the stats query, behind one cache-wide lock.
            assert other.result(timeout=1) == "stakers"
            assert not slow.done()
        finally:
            release.set()
        assert slow.result(timeout=WAIT) == "stats"


def test_concurrent_requests_for_one_key_run_the_query_once():
    cache = ShortCache(ttl_seconds=60)
    calls = 0
    calls_lock = threading.Lock()
    started = threading.Event()
    release = threading.Event()

    def compute():
        nonlocal calls
        with calls_lock:
            calls += 1
        started.set()
        release.wait(WAIT)
        return object()

    with ThreadPoolExecutor(max_workers=8) as pool:
        first = pool.submit(cache.get, "stats", compute)
        assert started.wait(WAIT)
        rest = [pool.submit(cache.get, "stats", compute) for _ in range(7)]
        release.set()
        values = [first.result(timeout=WAIT)] + [f.result(timeout=WAIT) for f in rest]

    assert calls == 1
    assert all(value is values[0] for value in values)


def test_a_failed_query_is_not_cached_and_the_next_caller_retries():
    cache = ShortCache(ttl_seconds=60)

    def broken():
        raise RuntimeError("database went away")

    with pytest.raises(RuntimeError):
        cache.get("stats", broken)
    assert cache.get("stats", lambda: "fresh") == "fresh"
    assert cache.get("stats", lambda: "not called") == "fresh"


def test_expired_entries_are_recomputed():
    cache = ShortCache(ttl_seconds=0)
    assert cache.get("stats", lambda: 1) == 1
    assert cache.get("stats", lambda: 2) == 2
