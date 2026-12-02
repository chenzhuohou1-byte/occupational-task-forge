#!/usr/bin/env python3
"""网关 token 上限参数协商回归测试；纯离线，不调用模型。"""
import io
import json
import os
import sys
import unittest
import urllib.error
from types import SimpleNamespace
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from pipeline import llm  # noqa: E402


def rejected(param="max_tokens", message=None, status=400):
    detail = {"error": {"param": param, "message": message or (
        "Unsupported parameter: 'max_tokens' is not supported with this model. "
        "Use 'max_completion_tokens' instead.")}}
    return urllib.error.HTTPError("https://test.invalid", status, "Bad Request", {},
                                  io.BytesIO(json.dumps(detail).encode()))


def response(stream=False):
    choice = {"message": {"content": "OK"}, "finish_reason": "stop"}
    usage = {"prompt_tokens": 2, "completion_tokens": 3}
    if stream:
        packets = [
            {"choices": [{"delta": {"content": "OK"}, "finish_reason": "stop"}]},
            {"choices": [], "usage": usage},
        ]
        data = "".join("data: " + json.dumps(p) + "\n\n" for p in packets) + "data: [DONE]\n\n"
    else:
        data = json.dumps({"choices": [choice], "usage": usage})
    result = io.BytesIO(data.encode())
    result.headers = {}
    return result


def payloads(mock):
    return [json.loads(call.args[0].data) for call in mock.call_args_list]


class GatewayTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {"ALE_LLM_MAX_TOKENS": "32000",
            "ALE_LLM_REASONING_EFFORT": "low", "ALE_LLM_STREAM": "0",
            "ALE_LLM_RETRIES": "1"})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.client = llm.OpenAICompatClient(SimpleNamespace(model="gpt-6.1-sol",
            api_base="https://test.invalid/v1", api_key="test-key", api_key_env="UNUSED",
            temperature=0.2, verify_ssl=True))

    @patch.object(llm, "_ssl_context", return_value=None)
    @patch.object(llm.urllib.request, "urlopen")
    def test_explicit_negotiation_and_cache(self, opened, _ctx):
        opened.side_effect = [rejected(), response(), response()]
        first = self.client.chat([{"role": "user", "content": "test"}])
        self.client.chat([{"role": "user", "content": "next step"}])
        sent = payloads(opened)
        self.assertEqual(first.text, "OK")
        self.assertEqual(first.raw["attempt"], 1)  # 协商不消耗唯一的重试名额
        self.assertEqual(first.raw["request"]["max_completion_tokens"], 32000)
        expected = dict(sent[0])
        expected["max_completion_tokens"] = expected.pop("max_tokens")
        self.assertEqual(sent[1], expected)  # 不改变任何其他参数
        self.assertNotIn("max_tokens", sent[2])
        self.assertEqual(sent[2]["max_completion_tokens"], 32000)
        self.assertEqual(sent[2]["reasoning_effort"], "low")

    @patch.object(llm, "_ssl_context", return_value=None)
    @patch.object(llm.urllib.request, "urlopen")
    def test_sonnet_request_unchanged(self, opened, _ctx):
        self.client.cfg.model = "Claude Sonnet 5.5"
        opened.return_value = response()
        result = self.client.chat([{"role": "user", "content": "test"}])
        sent = payloads(opened)[0]
        self.assertEqual(sent["max_tokens"], 32000)
        self.assertNotIn("max_completion_tokens", sent)
        self.assertNotIn("max_completion_tokens", result.raw["request"])

    @patch.object(llm, "_ssl_context", return_value=None)
    @patch.object(llm.urllib.request, "urlopen")
    def test_unrelated_rejection_not_adapted(self, opened, _ctx):
        opened.side_effect = rejected(param="temperature")
        with self.assertRaises(RuntimeError):
            self.client.chat([{"role": "user", "content": "test"}])
        self.assertEqual(opened.call_count, 1)
        self.assertEqual(self.client._token_limit_field, "max_tokens")
        self.assertIn("temperature", payloads(opened)[0])

    @patch.object(llm, "_ssl_context", return_value=None)
    @patch.object(llm.urllib.request, "urlopen")
    def test_streaming_negotiation(self, opened, _ctx):
        os.environ["ALE_LLM_STREAM"] = "1"
        opened.side_effect = [rejected(), response(stream=True)]
        result = self.client.chat([{"role": "user", "content": "test"}])
        self.assertEqual(result.text, "OK")
        self.assertEqual(result.completion_tokens, 3)
        self.assertTrue(payloads(opened)[1]["stream"])
        self.assertEqual(payloads(opened)[1]["stream_options"], {"include_usage": True})

    @patch.object(llm.time, "sleep")
    @patch.object(llm, "_ssl_context", return_value=None)
    @patch.object(llm.urllib.request, "urlopen")
    def test_transient_retry_still_works(self, opened, _ctx, slept):
        os.environ["ALE_LLM_RETRIES"] = "2"
        opened.side_effect = [rejected(), rejected(status=429), response()]
        result = self.client.chat([{"role": "user", "content": "test"}])
        self.assertEqual(result.raw["attempt"], 2)
        self.assertEqual(opened.call_count, 3)
        slept.assert_called_once_with(8.0)
        self.assertTrue(all("max_completion_tokens" in p for p in payloads(opened)[1:]))

    def test_malformed_or_ambiguous_error_rejected(self):
        bad = urllib.error.HTTPError("https://test.invalid", 400, "Bad Request", {},
                                     io.BytesIO(b"not JSON"))
        self.assertFalse(llm._requires_completion_tokens(bad))
        self.assertFalse(llm._requires_completion_tokens(rejected(message="Invalid max_tokens")))
        self.assertFalse(llm._requires_completion_tokens(rejected(status=500)))
        self.assertFalse(llm._requires_completion_tokens(ConnectionError("max_tokens")))


if __name__ == "__main__":
    unittest.main()
