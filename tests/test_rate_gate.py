"""并发闸门回归：同账号请求必须串行，退出时释放。"""
from __future__ import annotations

import threading
import time
import unittest

from core.governance import RateGate


class RateGateTests(unittest.TestCase):
    def test_same_account_serializes_concurrent_calls(self) -> None:
        gate = RateGate(min_interval_ms=0, max_wait_s=2.0)
        active = 0
        peak = 0
        guard = threading.Lock()

        def worker() -> None:
            nonlocal active, peak
            with gate.slot("workbuddy", "u1"):
                with guard:
                    active += 1
                    peak = max(peak, active)
                time.sleep(0.05)
                with guard:
                    active -= 1

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=3)
        self.assertEqual(peak, 1)

    def test_lock_released_after_exception(self) -> None:
        gate = RateGate(min_interval_ms=0, max_wait_s=1.0)
        with self.assertRaises(ValueError):
            with gate.slot("workbuddy", "u2"):
                raise ValueError("boom")
        # 第二次应能立即拿到锁（未因异常死锁）
        acquired = False
        with gate.slot("workbuddy", "u2") as ok:
            acquired = ok
        self.assertTrue(acquired)


if __name__ == "__main__":
    unittest.main()
