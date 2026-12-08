from collections.abc import Callable
from math import isqrt
from time import perf_counter

import fastmath

def is_primte(n: int) -> bool:
    if n < 2:
        return False
    for d in range(2, isqrt(n) + 1):
        if n % d == 0:
            return False
    return True

def count_primes(limit: int) -> int:
    return sum
