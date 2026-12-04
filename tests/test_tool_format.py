"""工具调用 JSON 修复回归：WorkBuddy 原生路径也会用到 hub._repair_tool_json。"""
from __future__ import annotations

import unittest

from hub import _openai_to_anthropic, _repair_tool_json


class RepairToolJsonTests(unittest.TestCase):
    def test_truncated_json_repaired(self) -> None:
        self.assertEqual(_repair_tool_json('{"x": 1'), {"x": 1})

    def test_string_truncation_not_repaired(self) -> None:
        self.assertIsNone(_repair_tool_json('{"x": "hel'))

    def test_unrepairable_json_returns_none(self) -> None:
        self.assertIsNone(_repair_tool_json('{"x": '))

    def test_conversion_reports_error_instead_of_empty_input(self) -> None:
        result = {"choices": [{"message": {"tool_calls": [
            {"id": "c1", "function": {"name": "f", "arguments": '{"x": '}}
        ]}}]}
        amsg = _openai_to_anthropic(result, "m")
        self.assertEqual(amsg.get("type"), "error")


if __name__ == "__main__":
    unittest.main()
