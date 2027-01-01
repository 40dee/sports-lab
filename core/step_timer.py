"""Wall time, CPU time and memory per step, for log lines only."""

import logging
from contextlib import contextmanager
from time import monotonic, thread_time
from uuid import uuid4

from sports_api.memory import memory_mib

LOG = logging.getLogger('uvicorn.error')


class StepTimer:
    def __init__(self, view):
        self.view = view
        # Lines from two builds running at once stay tellable apart.
        self.run = uuid4().hex[:8]
        self.sums = {}

    def log(self, name, wall, cpu, **extra):
        details = ''.join(f' {key}={value}' for key, value in extra.items())
        LOG.info('%s_step run=%s name=%s duration_ms=%d cpu_ms=%d rss_mib=%.1f%s',
                 self.view, self.run, name, wall * 1000, cpu * 1000, memory_mib(), details)

    @contextmanager
    def step(self, name, **extra):
        wall, cpu = monotonic(), thread_time()
        try:
            yield
        finally:
            self.log(name, monotonic() - wall, thread_time() - cpu, **extra)

    def timed(self, name, function):
        """Log every call of `function` as its own step."""
        def run(*args, **kwargs):
            with self.step(name):
                return function(*args, **kwargs)
        return run

    def summed(self, name, function):
        """Add up many small calls; `report` logs them as one line."""
        total = self.sums.setdefault(name, [0.0, 0.0, 0])

        def run(*args, **kwargs):
            wall, cpu = monotonic(), thread_time()
            try:
                return function(*args, **kwargs)
            finally:
                total[0] += monotonic() - wall
                total[1] += thread_time() - cpu
                total[2] += 1
        return run

    def report(self):
        for name, (wall, cpu, calls) in self.sums.items():
            self.log(name, wall, cpu, calls=calls)
