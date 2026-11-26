"""工具定义格式回归：Trae 要求 parameters 为 JSON 字符串，其它平台为对象。"""
from __future__ import annotations

import json
import unittest

from core.protocols import _collect_sse, attach_tools
from hub import _openai_to_anthropic, _repair_tool_json


TOOLS = [{
    "type": "function",
    "function": {
        "name": "get_weather",
        "description": "天气",
        "parameters": {"type": "object", "properties": {"city": {"type": "string"}}},
    },
}]


class ToolFormatTests(unittest.TestCase):
    def test_trae_parameters_is_string(self) -> None:
        body: dict = {}
        attach_tools(body, {"tools": TOOLS}, "traework")
        params = body["tools"][0]["function"]["parameters"]
        self.assertIsInstance(params, str)
        self.assertEqual(json.loads(params), TOOLS[0]["function"]["parameters"])

    def test_other_platforms_keep_object(self) -> None:
        for platform in ("loomy", "xiaohuanxiong", "qoder-intl", "qwenwork", ""):
            body: dict = {}
            attach_tools(body, {"tools": TOOLS}, platform)
            self.assertIsInstance(body["tools"][0]["function"]["parameters"], dict, platform)


class ToolCallIsolationTests(unittest.TestCase):
    def test_parallel_calls_without_index_are_isolated_by_id(self) -> None:
        raw = "\n".join([
            'data: {"choices":[{"delta":{"tool_calls":[{"id":"call_a","function":{"name":"f","arguments":"{\\"x\\":1}"}}]}}]}',
            'data: {"choices":[{"delta":{"tool_calls":[{"id":"call_b","function":{"name":"g","arguments":"{\\"y\\":2}"}}]}}]}',
            'data: [DONE]',
        ])
        _, usage = _collect_sse(raw)
        calls = usage["__tool_calls__"]
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["id"], "call_a")
        self.assertEqual(json.loads(calls[0]["function"]["arguments"]), {"x": 1})
        self.assertEqual(calls[1]["id"], "call_b")
        self.assertEqual(json.loads(calls[1]["function"]["arguments"]), {"y": 2})

    def test_repeated_name_fragments_not_concatenated(self) -> None:
        raw = "\n".join([
            'data: {"choices":[{"delta":{"tool_calls":[{"id":"c1","function":{"name":"f","arguments":"{"}}]}}]}',
            'data: {"choices":[{"delta":{"tool_calls":[{"id":"c1","function":{"name":"f","arguments":"x":1}"}}]}}]}',
            'data: [DONE]',
        ])
        _, usage = _collect_sse(raw)
        self.assertEqual(usage["__tool_calls__"][0]["function"]["name"], "f")

    def test_same_call_argument_fragments_accumulate(self) -> None:
        raw = "\n".join([
            'data: {"choices":[{"delta":{"tool_calls":[{"id":"c1","function":{"name":"f","arguments":"{\\"x\\":"}}]}}]}',
            'data: {"choices":[{"delta":{"tool_calls":[{"id":"c1","function":{"arguments":"1}"}}]}}]}',
            'data: [DONE]',
        ])
        _, usage = _collect_sse(raw)
        calls = usage["__tool_calls__"]
        self.assertEqual(len(calls), 1)
        self.assertEqual(json.loads(calls[0]["function"]["arguments"]), {"x": 1})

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
