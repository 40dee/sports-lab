"""Run one heavy build at a time; requests that waited for the same one share it."""

from threading import Lock
from time import monotonic

MAX_KEPT = 8


class SingleBuild:
    def __init__(self):
        self.lock = Lock()
        self.finished = {}

    def run(self, key, build):
        """Return (result, shared). A result is shared only with requests that were already waiting."""
        arrived = monotonic()
        with self.lock:
            done = self.finished.get(key)
            if done and done[0] >= arrived:
                return done[1], True
            result = build()
            self.finished.pop(key, None)
            if len(self.finished) >= MAX_KEPT:
                self.finished.pop(next(iter(self.finished)))
            self.finished[key] = (monotonic(), result)
            return result, False
