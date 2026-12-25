"""Limits on wrong sign-in tries.

Counts are kept in memory: Xplogent runs as one process per data directory, and a restart
clearing them costs an attacker nothing they could use (they can't restart it).

Someone already signed in is never affected: a session token is 256 random bits, so there
is nothing to guess and nothing to slow down. The limits are on *starting* a sign-in:

* one name from one address: 5 wrong passwords in 15 minutes;
* one address, whatever the names: 30 (an office of people shares one address);
* one name from anywhere: 50 (a proxy or a faked X-Forwarded-For can vary the address);
* the shared key: 10 *different* wrong keys from one address, 100 in all. Every open tab
  repeating the same old key after it was changed is one wrong key, not fifty.
"""

from __future__ import annotations

import hashlib
import math
import threading
import time
from collections import OrderedDict

WINDOW_S = 15 * 60
MAX_TRACKED = 20_000
# A key this long can't be guessed, so it is accepted even while its address is being
# slowed down: nobody can lock the owner out by typing nonsense.
STRONG_KEY = 32


class Throttle:
    """At most ``limit`` marks per subject in a sliding window."""

    def __init__(self, limit: int, window: float = WINDOW_S, clock=time.monotonic) -> None:
        self.limit = limit
        self.window = window
        self.clock = clock
        self._marks: OrderedDict[str, OrderedDict[str, float]] = OrderedDict()
        self._lock = threading.Lock()
        self._n = 0

    def _live(self, subject: str) -> OrderedDict[str, float]:
        marks = self._marks.get(subject)
        if marks is None:
            return OrderedDict()
        cutoff = self.clock() - self.window
        while marks and next(iter(marks.values())) <= cutoff:
            marks.popitem(last=False)
        if not marks:
            self._marks.pop(subject, None)
        return marks

    def wait(self, subject: str) -> int:
        """Seconds until this subject may try again; 0 = now."""
        with self._lock:
            marks = self._live(subject)
            if len(marks) < self.limit:
                return 0
            return max(1, math.ceil(next(iter(marks.values())) + self.window - self.clock()))

    def take(self, subject: str, what: str = "") -> int:
        """Count one try *before* it is checked, so tries sent at the same moment can't
        slip past together. Returns the wait when there are none left (nothing counted).
        The same ``what`` twice (a repeated wrong key) counts once."""
        mark = hashlib.sha256(what.encode()).hexdigest()[:24] if what else ""
        with self._lock:
            marks = self._live(subject)
            if mark and mark in marks:
                return 0 if len(marks) < self.limit else self._wait(marks)
            if len(marks) >= self.limit:
                return self._wait(marks)
            self._n += 1
            marks[mark or f"#{self._n}"] = self.clock()
            self._marks[subject] = marks
            self._marks.move_to_end(subject)
            while len(self._marks) > MAX_TRACKED:
                self._marks.popitem(last=False)
            return 0

    def _wait(self, marks: OrderedDict[str, float]) -> int:
        return max(1, math.ceil(next(iter(marks.values())) + self.window - self.clock()))

    def undo(self, subject: str) -> None:
        """Take back the latest mark (the try was right after all)."""
        with self._lock:
            marks = self._live(subject)
            if marks:
                marks.popitem()

    def clear(self, subject: str) -> None:
        with self._lock:
            self._marks.pop(subject, None)


name_from_address = Throttle(5)
address = Throttle(30)
name_anywhere = Throttle(50)
key_from_address = Throttle(10)
key_anywhere = Throttle(100)
ALL = (name_from_address, address, name_anywhere, key_from_address, key_anywhere)


def reset() -> None:
    """For tests."""
    for t in ALL:
        t._marks.clear()


def take_password_try(username: str, ip: str) -> int:
    """Count a password try; the seconds to wait when it isn't allowed."""
    pair = f"{username}\n{ip}"
    wait = max(name_from_address.wait(pair), address.wait(ip), name_anywhere.wait(username))
    if wait:
        return wait
    return max(name_from_address.take(pair), address.take(ip), name_anywhere.take(username))


def password_was_right(username: str, ip: str) -> None:
    name_from_address.clear(f"{username}\n{ip}")
    address.undo(ip)
    name_anywhere.undo(username)


def key_wait(ip: str) -> int:
    return max(key_from_address.wait(ip), key_anywhere.wait("*"))


def wrong_key(key: str, ip: str) -> int:
    """Count a wrong shared key; the seconds to wait when there are no tries left."""
    return max(key_from_address.take(ip, key), key_anywhere.take("*", key))


def minutes(wait: int) -> str:
    n = max(1, math.ceil(wait / 60))
    return "a minute" if n == 1 else f"{n} minutes"
