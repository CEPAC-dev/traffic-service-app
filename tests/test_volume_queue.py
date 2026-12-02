import os
import threading
import time
import unittest
from unittest import mock

from trafficlens.services.volume_queue import (
    VolumeCalculationQueue,
    configured_max_concurrent,
)


class VolumeCalculationQueueTests(unittest.TestCase):
    def test_five_calculations_respect_configured_concurrency(self):
        with mock.patch.dict(os.environ, {"VOLUME_MAX_CONCURRENT": "2"}):
            max_concurrent = configured_max_concurrent()
        queue = VolumeCalculationQueue(max_concurrent)
        lock = threading.Lock()
        active = 0
        peak_active = 0

        def fake_calculation():
            nonlocal active, peak_active
            with lock:
                active += 1
                peak_active = max(peak_active, active)
            time.sleep(0.03)
            with lock:
                active -= 1

        futures = [
            queue.submit(request_id, fake_calculation)
            for request_id in range(1, 6)
        ]
        for future in futures:
            future.result(timeout=2)

        self.assertLessEqual(peak_active, max_concurrent)
        self.assertEqual(peak_active, max_concurrent)

    def test_invalid_concurrency_setting_is_rejected(self):
        with mock.patch.dict(os.environ, {"VOLUME_MAX_CONCURRENT": "0"}):
            with self.assertRaisesRegex(RuntimeError, "positive integer"):
                configured_max_concurrent()

    def test_failed_calculation_does_not_block_the_next_job(self):
        queue = VolumeCalculationQueue(1)

        def fail():
            raise RuntimeError("fake calculation failed")

        failed = queue.submit(1, fail)
        with self.assertRaisesRegex(RuntimeError, "fake calculation failed"):
            failed.result(timeout=2)

        succeeded = queue.submit(2, lambda: "finished")
        self.assertEqual(succeeded.result(timeout=2), "finished")
