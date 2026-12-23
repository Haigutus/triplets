"""Step durations in the debug log."""
import time


def log_duration(logger, text, start_time):
    """Log the time since *start_time* (``time.perf_counter()``) when *logger* is at DEBUG;
    returns the time now, the start of the next step."""
    end_time = time.perf_counter()
    logger.debug("%s: %.3f s", text, end_time - start_time)
    return end_time
