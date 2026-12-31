"""Process memory for log lines."""

import os
import resource


def memory_mib():
    try:
        with open('/proc/self/statm', encoding='ascii') as statm:
            return round(int(statm.readline().split()[1]) * os.sysconf('SC_PAGE_SIZE') / 2**20, 1)
    except (OSError, ValueError, IndexError):
        return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1)
