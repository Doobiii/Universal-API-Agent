"""Deterministic PRNG shared bit-for-bit with the Node implementation (src/prng.js)."""

import math
import random

_M32 = 0xFFFFFFFF


def fnv1a(text: str) -> int:
    value = 0x811C9DC5
    for byte in text.encode("utf-8"):
        value ^= byte
        value = (value * 0x01000193) & _M32
    return value


def _imul(a: int, b: int) -> int:
    return (a * b) & _M32


class Rng:
    """mulberry32."""

    def __init__(self, seed: int):
        self.state = seed & _M32

    def next(self) -> float:
        self.state = (self.state + 0x6D2B79F5) & _M32
        t = self.state
        t = _imul(t ^ (t >> 15), t | 1)
        t ^= (t + _imul(t ^ (t >> 7), t | 61)) & _M32
        return ((t ^ (t >> 14)) & _M32) / 4294967296

    def int(self, low, high) -> int:
        return math.floor(self.next() * (high - low + 1)) + low

    def pick(self, items):
        return items[self.int(0, len(items) - 1)]

    def bool(self) -> bool:
        return self.next() < 0.5


def random_seed() -> int:
    return random.getrandbits(32)
