"""缓存命中率透传回归测试：上游 usage 的 cache 字段必须出现在给客户端的响应里。

ccswitch 等统计工具读Anthropic 的 cache_read_input_tokens / OpenAI 的
prompt_tokens_details.cached_tokens；此前网关内部记录了 cached 却没透传。
"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import core.workbuddy_native as wn  # noqa: E402


def sse(chunks: list[dict]) -> str:
    return "\n".join("data: " + json.dumps(c, ensure_ascii=False) for c in chunks) + "\n\n"


class TestCacheUsagePassthrough(unittest.TestCase):
    def test_anthropic_message_start_and_delta_have_cache_fields(self):
        """Anthropic 流：message_start 与 message_delta 都带缓存字段。"""
        t = wn.AnthropicTranslator("m", 100)
        t.set_cache_usage(read=452480, creation=12)
        out = []
        t._started(out)
        ev, data = out[0]
        self.assertEqual(ev, "message_start")
        self.assertEqual(data["message"]["usage"]["cache_read_input_tokens"], 452480)
        self.assertEqual(data["message"]["usage"]["cache_creation_input_tokens"], 12)
        tail = t.finish()
        delta = [d for e, d in tail if e == "message_delta"][0]
        self.assertEqual(delta["usage"]["cache_read_input_tokens"], 452480)
        self.assertEqual(delta["usage"]["cache_creation_input_tokens"], 12)

    def test_openai_response_has_prompt_tokens_details(self):
        """OpenAI 路径：最终响应 usage 带 prompt_tokens_details.cached_tokens。"""
        cred = wn.Credential(
            uid="u", uin="u", nickname="n", access_token="t", refresh_token=None,
            expires_at=None, refresh_expires_at=None, domain=None, enterprise_id=None)
        chunks = [
            {"choices": [{"delta": {"content": "hi"}}]},
            {"choices": [], "usage": {"prompt_tokens": 100, "completion_tokens": 5,
                                      "prompt_cache_hit_tokens": 80,
                                      "prompt_cache_creation_tokens": 7}},
        ]
        with patch.object(wn, "_load_cfg", return_value={}), \
             patch.object(wn.POOL, "pick", return_value=cred), \
             patch.object(wn.POOL, "token_for", return_value="t"), \
             patch.object(wn, "forward_chat", return_value=(200, sse(chunks))), \
             patch.object(wn, "_log_usage"), patch.object(wn, "_log"):
            result = wn.chat_sync("m", {"messages": [{"role": "user", "content": "hi"}]})
        self.assertNotIn("error", result)
        usage = result["usage"]
        self.assertEqual(usage["prompt_tokens_details"]["cached_tokens"], 80)
        self.assertEqual(usage["cache_creation_input_tokens"], 7)

    def test_reasoning_and_usage_extra(self):
        t = wn.AnthropicTranslator("model")
        t.set_cache_usage(read=3, creation=4, reasoning=18, miss=31,
                          extra={"credit": 0.01, "quota": None})
        u = t._usage(output=9)
        self.assertEqual(u["reasoning_tokens"], 18)
        self.assertEqual(u["cache_read_input_tokens"], 3)
        self.assertEqual(u["cache_creation_input_tokens"], 4)
        self.assertEqual(u["x-wb-usage"]["credit"], 0.01)
        self.assertIn("quota", u["x-wb-usage"])

    def test_openai_reasoning_and_extra(self):
        cred = wn.Credential(uid="u", uin="u", nickname="n", access_token="t",
                             refresh_token=None, expires_at=None,
                             refresh_expires_at=None, domain=None, enterprise_id=None)
        chunks = [
            {"choices": [{"delta": {"content": "hi"}}]},
            {"choices": [], "usage": {
                "prompt_tokens": 31, "completion_tokens": 5,
                "completion_tokens_details": {"reasoning_tokens": 18},
                "prompt_cache_miss_tokens": 31,
                "credit": 0.02, "original_credit": 0.03, "quota": {"percent": 69},
            }},
        ]
        with patch.object(wn, "_load_cfg", return_value={}), \
             patch.object(wn.POOL, "pick", return_value=cred), \
             patch.object(wn.POOL, "token_for", return_value="t"), \
             patch.object(wn, "forward_chat", return_value=(200, sse(chunks))), \
             patch.object(wn, "_log_usage"), patch.object(wn, "_log"):
            result = wn.chat_sync("m", {"messages": [{"role": "user", "content": "hi"}]})
        usage = result["usage"]
        self.assertEqual(usage["completion_tokens_details"]["reasoning_tokens"], 18)
        self.assertEqual(usage["x-wb-usage"]["credit"], 0.02)
        self.assertEqual(usage["x-wb-usage"]["quota"]["percent"], 69)


if __name__ == "__main__":
    unittest.main()
