"""Bounded in-process queue for MATLAB volume calculations."""

import logging
import os
import threading
from concurrent.futures import ThreadPoolExecutor


_logger = logging.getLogger(__name__)


def configured_max_concurrent():
    raw_value = os.environ.get("VOLUME_MAX_CONCURRENT", "1")
    try:
        value = int(raw_value)
    except ValueError as exc:
        raise RuntimeError("VOLUME_MAX_CONCURRENT must be a positive integer.") from exc
    if value < 1:
        raise RuntimeError("VOLUME_MAX_CONCURRENT must be a positive integer.")
    return value


class VolumeCalculationQueue:
    def __init__(self, max_concurrent):
        if isinstance(max_concurrent, bool) or not isinstance(max_concurrent, int) or max_concurrent < 1:
            raise ValueError("max_concurrent must be a positive integer.")
        self._executor = ThreadPoolExecutor(
            max_workers=max_concurrent,
            thread_name_prefix="volume-calculation",
        )
        self._lock = threading.Lock()
        self._queued = 0

    def submit(self, request_id, target, *args):
        with self._lock:
            self._queued += 1
            queue_length = self._queued
        _logger.info(
            "MATLAB volume calculation queued request=%s queue_length=%s",
            request_id,
            queue_length,
        )

        def run():
            with self._lock:
                self._queued -= 1
                queue_length = self._queued
            _logger.info(
                "MATLAB volume calculation started request=%s queue_length=%s",
                request_id,
                queue_length,
            )
            try:
                return target(*args)
            finally:
                _logger.info("MATLAB volume calculation finished request=%s", request_id)

        try:
            return self._executor.submit(run)
        except Exception:
            with self._lock:
                self._queued -= 1
            raise


volume_calculation_queue = VolumeCalculationQueue(configured_max_concurrent())
