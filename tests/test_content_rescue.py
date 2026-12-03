"""#14 内容救援记忆：shape key 稳定性、TTL/LRU、记忆命中/失败跳过。"""
from __future__ import annotations

import time
import unittest

from core import workbuddy_native as wn


class ShapeKeyTests(unittest.TestCase):
    def test_stable_and_distinct(self):
        a = {"system": "You are helpful", "messages": [], "tools": []}
        b = {"system": "You are helpful", "messages": [{"role": "user", "content": "x"}], "tools": []}
        c = {"system": "Different", "messages": [], "tools": []}
        self.assertEqual(wn._strip_shape_key(a, "m"), wn._strip_shape_key(b, "m"))  # user 正文不纳入
        self.assertNotEqual(wn._strip_shape_key(a, "m"), wn._strip_shape_key(c, "m"))
        self.assertNotEqual(wn._strip_shape_key(a, "m"), wn._strip_shape_key(a, "other"))

    def test_system_list_order_insensitive(self):
        a = {"system": [{"type": "text", "text": "A"}, {"type": "text", "text": "B"}], "tools": []}
        b = {"system": [{"type": "text", "text": "B"}, {"type": "text", "text": "A"}], "tools": []}
        self.assertEqual(wn._strip_shape_key(a, "m"), wn._strip_shape_key(b, "m"))

    def test_system_in_messages_distinguishes_shape(self):
        """build_upstream_body 把 system 翻译成 messages[0]，不同 system 必须不同 hash。"""
        a = {"messages": [{"role": "system", "content": "You are A"},
                          {"role": "user", "content": "hi"}], "tools": []}
        b = {"messages": [{"role": "system", "content": "You are B"},
                          {"role": "user", "content": "hi"}], "tools": []}
        self.assertNotEqual(wn._strip_shape_key(a, "m"), wn._strip_shape_key(b, "m"))


class MemoryTests(unittest.TestCase):
    def setUp(self):
        self._saved = dict(wn._STRIP_MEMORY)
        wn._STRIP_MEMORY.clear()

    def tearDown(self):
        wn._STRIP_MEMORY.clear()
        wn._STRIP_MEMORY.update(self._saved)

    def test_put_get_ttl(self):
        wn._strip_memory_put("k", "ok")
        self.assertEqual(wn._strip_memory_get("k"), "ok")
        wn._STRIP_MEMORY["k"] = ("ok", time.time() - wn._STRIP_MEMORY_TTL - 1)
        self.assertIsNone(wn._strip_memory_get("k"))
        self.assertNotIn("k", wn._STRIP_MEMORY)

    def test_lru_eviction(self):
        wn._STRIP_MEMORY_MAX = 3
        try:
            for i in range(5):
                wn._strip_memory_put(f"k{i}", "ok")
            self.assertEqual(len(wn._STRIP_MEMORY), 3)
            self.assertIn("k4", wn._STRIP_MEMORY)
        finally:
            wn._STRIP_MEMORY_MAX = 2000


if __name__ == "__main__":
    unittest.main()
