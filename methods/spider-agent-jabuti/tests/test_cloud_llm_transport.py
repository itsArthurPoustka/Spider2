import copy
import os
import unittest
from unittest.mock import MagicMock, patch

import requests

from spider_agent.agent import models
from spider_agent.agent.agents import PromptAgent
from spider_agent.agent.models import (
    ProviderInfraError,
    call_llm,
    get_last_llm_meta,
    get_last_llm_usage,
    resolve_llm_config,
)


def _make_response(status_code, json_data=None, headers=None, text=""):
    resp = MagicMock()
    resp.status_code = status_code
    resp.headers = headers or {}
    resp.text = text
    if isinstance(json_data, Exception):
        resp.json.side_effect = json_data
    else:
        resp.json.return_value = json_data
    return resp


def _make_agent(model="groq/llama-3.3-70b-versatile", provider="groq", max_steps=5):
    mock_env = MagicMock()
    mock_env.task_config = {
        "instance_id": "test_task_001",
        "question": "List active institutions.",
        "type": "PostgreSQL",
    }
    agent = PromptAgent(model=model, provider=provider, max_steps=max_steps)
    agent.set_env_and_task(mock_env)
    return agent


class TestResolveLLMConfig(unittest.TestCase):
    def test_explicit_provider_groq(self):
        with patch.dict(os.environ, {"GROQ_API_KEY": "gsk_test_key", "OPENAI_API_KEY": "sk_test"}, clear=True):
            model, provider, endpoint, api_key = resolve_llm_config(
                {"model": "llama-3.3-70b-versatile", "provider": "groq"}
            )
        self.assertEqual(model, "llama-3.3-70b-versatile")
        self.assertEqual(provider, "groq")
        self.assertEqual(endpoint, "https://api.groq.com/openai/v1/chat/completions")
        self.assertEqual(api_key, "gsk_test_key")

    def test_prefixed_model_groq(self):
        with patch.dict(os.environ, {"GROQ_API_KEY": "gsk_prefixed"}, clear=True):
            model, provider, endpoint, api_key = resolve_llm_config(
                {"model": "groq/llama-3.3-70b-versatile"}
            )
        self.assertEqual(model, "llama-3.3-70b-versatile")
        self.assertEqual(provider, "groq")
        self.assertEqual(endpoint, "https://api.groq.com/openai/v1/chat/completions")
        self.assertEqual(api_key, "gsk_prefixed")

    def test_explicit_base_url_with_groq_api_key(self):
        with patch.dict(os.environ, {"GROQ_API_KEY": "gsk_explicit_url"}, clear=True):
            model, provider, endpoint, api_key = resolve_llm_config(
                {
                    "model": "llama-3.3-70b-versatile",
                    "provider": "groq",
                    "base_url": "https://api.groq.com/openai/v1",
                }
            )
        self.assertEqual(model, "llama-3.3-70b-versatile")
        self.assertEqual(provider, "groq")
        self.assertEqual(endpoint, "https://api.groq.com/openai/v1/chat/completions")
        self.assertEqual(api_key, "gsk_explicit_url")

    def test_explicit_base_url_normalization_and_local_vs_remote_key(self):
        with patch.dict(os.environ, {}, clear=True):
            _, prov_local, ep_local, key_local = resolve_llm_config(
                {"model": "qwen2.5-coder:32b", "base_url": "http://localhost:11434"}
            )
            _, prov_remote, ep_remote, key_remote = resolve_llm_config(
                {"model": "custom-model", "base_url": "https://proxy.example.com/v1/"}
            )
        self.assertEqual(prov_local, "openai_compatible")
        self.assertEqual(ep_local, "http://localhost:11434/v1/chat/completions")
        self.assertEqual(key_local, "ollama")
        self.assertEqual(prov_remote, "openai_compatible")
        self.assertEqual(ep_remote, "https://proxy.example.com/v1/chat/completions")
        self.assertEqual(key_remote, "")

    def test_provider_openai_and_ollama(self):
        with patch.dict(os.environ, {"OPENAI_API_KEY": "sk_openai_123"}, clear=True):
            m1, p1, e1, k1 = resolve_llm_config({"model": "gpt-4o", "provider": "openai"})
            m2, p2, e2, k2 = resolve_llm_config({"model": "qwen2.5-coder:32b", "provider": "ollama"})
        self.assertEqual((m1, p1, e1, k1), ("gpt-4o", "openai", "https://api.openai.com/v1/chat/completions", "sk_openai_123"))
        self.assertEqual((m2, p2, e2, k2), ("qwen2.5-coder:32b", "ollama", "http://localhost:11434/v1/chat/completions", "ollama"))

    def test_additional_openai_compatible_providers(self):
        with patch.dict(
            os.environ,
            {
                "DEEPSEEK_API_KEY": "ds_key",
                "OPENROUTER_API_KEY": "or_key",
                "TOGETHER_API_KEY": "tg_key",
            },
            clear=True,
        ):
            ds = resolve_llm_config({"model": "deepseek/deepseek-chat"})
            or_cfg = resolve_llm_config({"model": "openrouter/anthropic/claude-3.5-sonnet"})
            tg = resolve_llm_config({"model": "together/meta-llama/Llama-3.3-70B-Instruct-Turbo"})
        self.assertEqual(ds, ("deepseek-chat", "deepseek", "https://api.deepseek.com/v1/chat/completions", "ds_key"))
        self.assertEqual(
            or_cfg,
            ("anthropic/claude-3.5-sonnet", "openrouter", "https://openrouter.ai/api/v1/chat/completions", "or_key"),
        )
        self.assertEqual(
            tg,
            ("meta-llama/Llama-3.3-70B-Instruct-Turbo", "together", "https://api.together.xyz/v1/chat/completions", "tg_key"),
        )

    def test_explicit_provider_preserves_foreign_vendor_prefix_and_strips_own(self):
        with patch.dict(
            os.environ,
            {"GROQ_API_KEY": "gsk_test", "OPENROUTER_API_KEY": "or_test"},
            clear=True,
        ):
            groq_oss = resolve_llm_config({"provider": "groq", "model": "openai/gpt-oss-120b"})
            or_gpt4o = resolve_llm_config({"provider": "openrouter", "model": "openai/gpt-4o"})
            groq_own = resolve_llm_config({"provider": "groq", "model": "groq/llama-3.3-70b-versatile"})
            groq_inferred = resolve_llm_config({"model": "groq/llama-3.3-70b-versatile"})

        self.assertEqual(
            groq_oss,
            ("openai/gpt-oss-120b", "groq", "https://api.groq.com/openai/v1/chat/completions", "gsk_test"),
        )
        self.assertEqual(
            or_gpt4o,
            ("openai/gpt-4o", "openrouter", "https://openrouter.ai/api/v1/chat/completions", "or_test"),
        )
        self.assertEqual(
            groq_own,
            ("llama-3.3-70b-versatile", "groq", "https://api.groq.com/openai/v1/chat/completions", "gsk_test"),
        )
        self.assertEqual(
            groq_inferred,
            ("llama-3.3-70b-versatile", "groq", "https://api.groq.com/openai/v1/chat/completions", "gsk_test"),
        )

    def test_scripted_model_call_ignores_stale_global_usage_and_meta(self):
        with patch("spider_agent.agent.agents.get_last_llm_usage", return_value={"prompt_tokens": 999, "completion_tokens": 111, "total_tokens": 1110}), \
             patch("spider_agent.agent.agents.get_last_llm_meta", return_value={"model": "stale", "retries": 5}):
            mock_env = MagicMock()
            mock_env.task_config = {
                "instance_id": "test_scripted_001",
                "question": "Test scripted isolation",
                "type": "PostgreSQL",
            }
            agent = PromptAgent(
                model="scripted-model",
                provider="scripted",
                model_call=lambda payload: (True, 'Thought: ok\nAction: Terminate(output="result.csv")'),
            )
            agent.set_env_and_task(mock_env)
            agent.predict("start")

        self.assertEqual(agent.tokens_prompt, 0)
        self.assertEqual(agent.tokens_completion, 0)
        self.assertEqual(agent.tokens_total, 0)
        self.assertEqual(agent.last_llm_meta, {})
        self.assertEqual(agent.llm_retries, 0)


class TestCloudLLMTransport(unittest.TestCase):
    @patch("spider_agent.agent.models.time.sleep")
    @patch("spider_agent.agent.models.requests.post")
    def test_multipart_text_flattened_without_mutating_payload(self, mock_post, mock_sleep):
        mock_post.return_value = _make_response(
            200,
            {
                "model": "llama-3.3-70b-versatile",
                "system_fingerprint": "fp_123",
                "choices": [{"message": {"content": "Thought: done\nAction: Terminate(output=\"result.csv\")"}}],
                "usage": {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20},
            },
        )
        original_messages = [
            {"role": "system", "content": [{"type": "text", "text": "You are a SQL agent."}]},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Line 1"},
                    {"type": "text", "text": "Line 2"},
                ],
            },
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Look at image"},
                    {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAA"}},
                ],
            },
        ]
        snapshot = copy.deepcopy(original_messages)
        payload = {
            "model": "groq/llama-3.3-70b-versatile",
            "api_key": "gsk_test",
            "messages": original_messages,
        }

        status, output = call_llm(payload)

        self.assertTrue(status)
        self.assertIn("Terminate", output)
        self.assertEqual(payload["messages"], snapshot)

        sent_json = mock_post.call_args.kwargs["json"]
        self.assertEqual(sent_json["messages"][0]["content"], "You are a SQL agent.")
        self.assertEqual(sent_json["messages"][1]["content"], "Line 1\nLine 2")
        self.assertIsInstance(sent_json["messages"][2]["content"], list)
        self.assertEqual(sent_json["messages"][2]["content"][1]["type"], "image_url")
        mock_sleep.assert_not_called()

    @patch("spider_agent.agent.models.time.sleep")
    @patch("spider_agent.agent.models.requests.post")
    def test_http_429_honors_retry_after_and_records_meta_and_usage(self, mock_post, mock_sleep):
        mock_post.side_effect = [
            _make_response(
                429,
                {"error": {"code": "rate_limit_exceeded", "message": "Rate limit reached"}},
                headers={"Retry-After": "2.5"},
            ),
            _make_response(
                200,
                {
                    "model": "llama-3.3-70b-versatile",
                    "system_fingerprint": "fp_groq_99",
                    "choices": [{"message": {"content": "Thought: ok\nAction: Terminate(output=\"result.csv\")"}}],
                    "usage": {"prompt_tokens": 110, "completion_tokens": 25, "total_tokens": 135},
                },
            ),
        ]

        status, output = call_llm(
            {
                "model": "groq/llama-3.3-70b-versatile",
                "api_key": "gsk_test",
                "messages": [{"role": "user", "content": [{"type": "text", "text": "Hello"}]}],
            }
        )

        self.assertTrue(status)
        self.assertIn("Terminate", output)
        self.assertEqual(mock_post.call_count, 2)
        mock_sleep.assert_called_once_with(2.5)

        usage = get_last_llm_usage()
        self.assertEqual(usage, {"prompt_tokens": 110, "completion_tokens": 25, "total_tokens": 135})

        meta = get_last_llm_meta()
        self.assertEqual(meta["model"], "llama-3.3-70b-versatile")
        self.assertEqual(meta["system_fingerprint"], "fp_groq_99")
        self.assertEqual(meta["provider"], "groq")
        self.assertEqual(meta["endpoint"], "https://api.groq.com/openai/v1/chat/completions")
        self.assertEqual(meta["retries"], 1)

    @patch("spider_agent.agent.models.time.sleep")
    @patch("spider_agent.agent.models.requests.post")
    def test_http_429_exhausted_raises_provider_infra_error_without_mutating_history(self, mock_post, mock_sleep):
        mock_post.return_value = _make_response(
            429,
            {"error": {"code": "rate_limit_exceeded", "message": "Too many requests"}},
            headers={"Retry-After": "1.0"},
        )

        agent = _make_agent()
        agent.history_messages.extend(
            [
                {"role": "user", "content": [{"type": "text", "text": "Observation: step 1"}]},
                {"role": "assistant", "content": [{"type": "text", "text": "Thought: t1\n\nAction: Bash(code=\"ls\")"}]},
            ]
        )
        initial_history = copy.deepcopy(agent.history_messages)

        with patch.dict(os.environ, {"GROQ_API_KEY": "gsk_test", "LLM_MAX_RETRIES": "3"}):
            with self.assertRaises(ProviderInfraError) as ctx:
                agent.predict("Observation: step 2")

        self.assertEqual(ctx.exception.code, "rate_limit_exceeded")
        self.assertEqual(len(agent.history_messages), len(initial_history))
        self.assertEqual(agent.history_messages, initial_history)
        self.assertEqual(mock_post.call_count, 3)
        self.assertEqual(mock_sleep.call_count, 2)

    @patch("spider_agent.agent.models.time.sleep")
    @patch("spider_agent.agent.models.requests.post")
    def test_http_401_fails_immediately_without_retry_or_sleep(self, mock_post, mock_sleep):
        mock_post.return_value = _make_response(
            401,
            {"error": {"code": "invalid_api_key", "message": "Invalid API key"}},
        )

        agent = _make_agent()
        initial_len = len(agent.history_messages)

        with patch.dict(os.environ, {"GROQ_API_KEY": "bad_key"}):
            with self.assertRaises(ProviderInfraError) as ctx:
                agent.predict("Observation: start")

        self.assertEqual(ctx.exception.code, "auth_error_401")
        self.assertEqual(mock_post.call_count, 1)
        mock_sleep.assert_not_called()
        self.assertEqual(len(agent.history_messages), initial_len)

    @patch("spider_agent.agent.models.time.sleep")
    @patch("spider_agent.agent.models.requests.post")
    def test_context_length_exceeded_trims_history_and_succeeds(self, mock_post, mock_sleep):
        mock_post.side_effect = [
            _make_response(
                400,
                {"error": {"code": "context_length_exceeded", "message": "Please reduce the length of the messages."}},
            ),
            _make_response(
                200,
                {
                    "model": "llama-3.3-70b-versatile",
                    "system_fingerprint": "fp_trimmed",
                    "choices": [{"message": {"content": 'Thought: trimmed ok\nAction: Terminate(output="result.csv")'}}],
                    "usage": {"prompt_tokens": 50, "completion_tokens": 10, "total_tokens": 60},
                },
            ),
        ]

        agent = _make_agent()
        agent.history_messages.extend(
            [
                {"role": "user", "content": [{"type": "text", "text": "Observation: old 1"}]},
                {"role": "assistant", "content": [{"type": "text", "text": "Thought: old\n\nAction: Bash(code=\"ls\")"}]},
                {"role": "user", "content": [{"type": "text", "text": "Observation: old 2"}]},
                {"role": "assistant", "content": [{"type": "text", "text": "Thought: old2\n\nAction: Bash(code=\"pwd\")"}]},
            ]
        )

        with patch.dict(os.environ, {"GROQ_API_KEY": "gsk_test"}):
            response, action = agent.predict("current obs")

        self.assertIn("Terminate", response)
        self.assertIsNotNone(action)
        self.assertEqual(mock_post.call_count, 2)
        mock_sleep.assert_not_called()
        self.assertEqual(agent.last_llm_meta.get("system_fingerprint"), "fp_trimmed")
        # System message preserved, 2 oldest messages trimmed, then 2 new messages added
        self.assertEqual(agent.history_messages[0]["role"], "system")
        self.assertEqual(len(agent.history_messages), 5)

    @patch("spider_agent.agent.models.time.sleep")
    @patch("spider_agent.agent.models.requests.post")
    def test_context_length_exceeded_minimal_history_raises_provider_infra_error(self, mock_post, mock_sleep):
        mock_post.return_value = _make_response(
            413,
            {"error": {"code": "request_too_large", "message": "Request has too many tokens"}},
        )

        agent = _make_agent()
        # Only system message + 1 turn (len == 3), cannot trim further without deleting system message
        agent.history_messages.extend(
            [
                {"role": "user", "content": [{"type": "text", "text": "Observation: step 1"}]},
                {"role": "assistant", "content": [{"type": "text", "text": "Thought: t\n\nAction: Bash(code=\"ls\")"}]},
            ]
        )
        self.assertEqual(len(agent.history_messages), 3)

        with patch.dict(os.environ, {"GROQ_API_KEY": "gsk_test"}):
            with self.assertRaises(ProviderInfraError) as ctx:
                agent.predict("next obs")

        self.assertEqual(ctx.exception.code, "context_length_exceeded")
        self.assertEqual(mock_post.call_count, 1)
        mock_sleep.assert_not_called()
        self.assertEqual(len(agent.history_messages), 3)
        self.assertEqual(agent.history_messages[0]["role"], "system")

    @patch("spider_agent.agent.models.time.sleep")
    @patch("spider_agent.agent.models.requests.post")
    def test_5xx_and_network_errors_backoff_and_raise(self, mock_post, mock_sleep):
        mock_post.side_effect = [
            _make_response(503, {"error": {"message": "Service unavailable"}}),
            requests.Timeout("timed out"),
        ]

        agent = _make_agent()
        with patch.dict(os.environ, {"GROQ_API_KEY": "gsk_test", "LLM_MAX_RETRIES": "2"}):
            with self.assertRaises(ProviderInfraError) as ctx:
                agent.predict("obs")

        self.assertEqual(ctx.exception.code, "provider_network_error")
        self.assertEqual(mock_post.call_count, 2)
        self.assertEqual(mock_sleep.call_count, 1)

    @patch("spider_agent.agent.models.time.sleep")
    @patch("spider_agent.agent.models.requests.post")
    def test_context_trim_cap_at_5_and_llm_retries_accumulation(self, mock_post, mock_sleep):
        agent = _make_agent()
        for i in range(7):
            agent.history_messages.extend(
                [
                    {"role": "user", "content": [{"type": "text", "text": f"Observation: step {i}"}]},
                    {"role": "assistant", "content": [{"type": "text", "text": f"Thought: t{i}\n\nAction: Bash(code=\"ls\")"}]},
                ]
            )
        self.assertEqual(len(agent.history_messages), 15)

        mock_post.return_value = _make_response(
            400,
            {"error": {"code": "context_length_exceeded", "message": "maximum context length exceeded"}},
        )
        with patch.dict(os.environ, {"GROQ_API_KEY": "gsk_test"}):
            with self.assertRaises(ProviderInfraError) as ctx:
                agent.predict("obs")

        self.assertEqual(ctx.exception.code, "context_length_exceeded")
        self.assertEqual(mock_post.call_count, 6)  # initial + 5 trims
        self.assertEqual(len(agent.history_messages), 5)  # 15 - 5*2 = 5
        mock_sleep.assert_not_called()

        # Verify llm_retries accumulates across successful retried calls
        mock_post.reset_mock()
        mock_post.side_effect = [
            _make_response(429, {"error": {"code": "rate_limit_exceeded"}}, headers={"Retry-After": "0.5"}),
            _make_response(
                200,
                {
                    "model": "llama-3.3-70b-versatile",
                    "system_fingerprint": "fp_retry",
                    "choices": [{"message": {"content": 'Thought: ok\nAction: Terminate(output="result.csv")'}}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
                },
            ),
        ]
        with patch.dict(os.environ, {"GROQ_API_KEY": "gsk_test"}):
            agent.predict("obs 2")
        self.assertEqual(agent.llm_retries, 1)
        self.assertEqual(agent.last_llm_meta.get("retries"), 1)
        mock_sleep.assert_called_once_with(0.5)

    @patch("spider_agent.agent.models.time.sleep")
    @patch("spider_agent.agent.models.requests.post")
    def test_http_403_and_5xx_exhaustion_codes(self, mock_post, mock_sleep):
        agent = _make_agent()
        mock_post.return_value = _make_response(403, {"error": {"code": "forbidden"}})
        with patch.dict(os.environ, {"GROQ_API_KEY": "gsk_test"}):
            with self.assertRaises(ProviderInfraError) as ctx_403:
                agent.predict("obs")
        self.assertEqual(ctx_403.exception.code, "auth_error_403")
        self.assertEqual(mock_post.call_count, 1)
        mock_sleep.assert_not_called()

        mock_post.reset_mock()
        mock_post.return_value = _make_response(503, {"error": {"message": "overloaded"}})
        with patch.dict(os.environ, {"GROQ_API_KEY": "gsk_test", "LLM_MAX_RETRIES": "2"}):
            with self.assertRaises(ProviderInfraError) as ctx_503:
                agent.predict("obs")
        self.assertEqual(ctx_503.exception.code, "provider_http_503")
        self.assertEqual(mock_post.call_count, 2)
        self.assertEqual(mock_sleep.call_count, 1)

    @patch("spider_agent.agent.models.requests.post")
    def test_missing_content_key_returns_empty_string(self, mock_post):
        mock_post.return_value = _make_response(
            200,
            {
                "model": "gemini-3.1-flash-lite",
                "choices": [{"index": 0, "finish_reason": "length", "message": {"role": "assistant"}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 16, "total_tokens": 26},
            },
        )
        ok, content = call_llm(
            {
                "model": "gemini-3.1-flash-lite",
                "provider": "openai_compatible",
                "base_url": "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
                "api_key": "test-key",
                "messages": [{"role": "user", "content": [{"type": "text", "text": "hi"}]}],
            }
        )
        self.assertTrue(ok)
        self.assertEqual(content, "")


if __name__ == "__main__":
    unittest.main()
