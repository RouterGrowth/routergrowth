"""Machine metrics. The hosted infrastructure panel is not part of the open-source router;
the request middleware still reads this process's memory."""


import os


def rss_mb() -> float | None:
    """This process's resident memory in MB. Cheap enough for every request;
    None where there is no /proc (a laptop)."""
    try:
        with open("/proc/self/statm") as f:
            return int(f.read().split()[1]) * os.sysconf("SC_PAGE_SIZE") / 1_048_576
    except (OSError, ValueError, IndexError):
        return None
