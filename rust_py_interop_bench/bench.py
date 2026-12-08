from collections.abc import Callable
from math import isqrt
from time import perf_counter

import fastmath


def is_prime(n: int) -> bool:
    if n < 2:
        return False
    for d in range(2, isqrt(n) + 1):
        if n % d == 0:
            return False
    return True


def count_primes(limit: int) -> int:
    return sum(is_prime(n) for n in range(limit))


def add(a: int, b: int) -> int:
    return a + b


def chatty(f: Callable[[int, int], int], times: int) -> int:
    """Call a tiny function many times from a Python loop"""
    total = 0
    for i in range(times):
        total = f(total, i)
    return total


def timed(fn: Callable[[], int], repeat: int = 3) -> tuple[int, float]:
    """Return the result and the best wall time of `repeat` runs."""
    best = float("inf")
    for _ in range(repeat):
        start = perf_counter()
        result = fn()
        best = min(best, perf_counter() - start)
    return result, best


def compare(title: str, py: Callable[[], int], rs: Callable[[], int]):
    py_result, py_time = timed(py)
    rs_result, rs_time = timed(rs)
    assert py_result == rs_result, "Python and Rust result differ"
    print(f"\n{title} (result = {py_result})")
    print(f"  Python: {py_time * 1000:9.2f} ms")
    print(f"  Rust:   {rs_time * 1000:9.2f} ms")
    print(f"  Speedup: {py_time / rs_time:.1f}x")


def main():
    limit, times = 2_000_000, 5_000_000
    compare(
        "count_primes: one FFI call",
        lambda: count_primes(limit),
        lambda: fastmath.count_primes(limit),
    )
    compare(
        "add: millions of FFI call",
        lambda: chatty(add, times),
        lambda: chatty(fastmath.add, times),
    )


if __name__ == "__main__":
    main()
