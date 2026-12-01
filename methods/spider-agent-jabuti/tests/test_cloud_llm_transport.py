import copy
import json
import os
from pathlib import Path
import shlex
import shutil
import tempfile
import unittest
from unittest.mock import MagicMock, patch
from uuid import uuid4

import requests

from akoflow import benchmark_task as bt
from akoflow import generate_akoflow_workflow as gen
from spider_agent.agent import models
from spider_agent.agent.agents import PromptAgent
from spider_agent.agent.models import (
    ProviderInfraError,
    _extract_error_code_and_message,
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

    def test_provider_gemini_resolution_key_priority_and_prefix_stripping(self):
        expected_ep = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
        with patch.dict(
            os.environ,
            {"GEMINI_API_KEY": "gem_primary", "GOOGLE_API_KEY": "goog_secondary", "OPENAI_API_KEY": "sk_fallback"},
            clear=True,
        ):
            explicit = resolve_llm_config({"model": "gemini-3.1-flash-lite", "provider": "gemini"})
            inferred_prefix = resolve_llm_config({"model": "gemini/gemini-3.1-flash-lite"})
            explicit_with_prefix = resolve_llm_config({"model": "gemini/gemini-2.5-flash", "provider": "gemini"})
            explicit_with_base_url = resolve_llm_config(
                {"model": "gemini-3.1-flash-lite", "provider": "gemini", "base_url": expected_ep + "/"}
            )
            foreign_prefix = resolve_llm_config({"model": "openai/gpt-4o", "provider": "gemini"})

        self.assertEqual(explicit, ("gemini-3.1-flash-lite", "gemini", expected_ep, "gem_primary"))
        self.assertEqual(inferred_prefix, ("gemini-3.1-flash-lite", "gemini", expected_ep, "gem_primary"))
        self.assertEqual(explicit_with_prefix, ("gemini-2.5-flash", "gemini", expected_ep, "gem_primary"))
        self.assertEqual(explicit_with_base_url, ("gemini-3.1-flash-lite", "gemini", expected_ep, "gem_primary"))
        self.assertEqual(foreign_prefix, ("openai/gpt-4o", "gemini", expected_ep, "gem_primary"))

        with patch.dict(os.environ, {"GOOGLE_API_KEY": "goog_only"}, clear=True):
            goog_cfg = resolve_llm_config({"model": "gemini-3.1-flash-lite", "provider": "gemini"})
        self.assertEqual(goog_cfg, ("gemini-3.1-flash-lite", "gemini", expected_ep, "goog_only"))

        with patch.dict(os.environ, {"OPENAI_API_KEY": "sk_only"}, clear=True):
            oai_cfg = resolve_llm_config({"model": "gemini-3.1-flash-lite", "provider": "gemini"})
        self.assertEqual(oai_cfg, ("gemini-3.1-flash-lite", "gemini", expected_ep, "sk_only"))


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

    @patch("spider_agent.agent.models.requests.post")
    def test_provider_gemini_routes_through_openai_compatible_without_legacy_override(self, mock_post):
        expected_ep = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
        mock_post.return_value = _make_response(
            200,
            {
                "model": "gemini-3.1-flash-lite",
                "choices": [{"message": {"content": 'Thought: ok\nAction: Terminate(output="chosen.csv")'}}],
                "usage": {"prompt_tokens": 15, "completion_tokens": 9, "total_tokens": 24},
            },
        )
        with patch.dict(os.environ, {"GEMINI_API_KEY": "gem_secret"}, clear=True):
            ok, content = call_llm(
                {
                    "model": "gemini/gemini-3.1-flash-lite",
                    "provider": "gemini",
                    "messages": [{"role": "user", "content": [{"type": "text", "text": "SELECT 1"}]}],
                }
            )
        self.assertTrue(ok)
        self.assertIn("Terminate", content)
        mock_post.assert_called_once()
        self.assertEqual(mock_post.call_args.args[0], expected_ep)
        self.assertEqual(mock_post.call_args.kwargs["headers"]["Authorization"], "Bearer gem_secret")
        self.assertEqual(mock_post.call_args.kwargs["json"]["model"], "gemini-3.1-flash-lite")
        meta = get_last_llm_meta()
        self.assertEqual(meta["provider"], "gemini")
        self.assertEqual(meta["endpoint"], expected_ep)

        # Even legacy model name routes through OpenAI-compatible transport when provider="gemini"
        mock_post.reset_mock()
        with patch.dict(os.environ, {"GOOGLE_API_KEY": "goog_secret"}, clear=True):
            ok_legacy, _ = call_llm(
                {
                    "model": "gemini-1.5-pro-latest",
                    "provider": "gemini",
                    "messages": [{"role": "user", "content": [{"type": "text", "text": "hi"}]}],
                }
            )
        self.assertTrue(ok_legacy)
        self.assertEqual(mock_post.call_args.args[0], expected_ep)
        self.assertEqual(mock_post.call_args.kwargs["headers"]["Authorization"], "Bearer goog_secret")

    @patch("spider_agent.agent.models.time.sleep")
    @patch("spider_agent.agent.models.requests.post")
    def test_list_wrapped_error_body_parsed_in_extract_and_transport(self, mock_post, mock_sleep):
        resp_402 = _make_response(
            402,
            [{"error": {"code": 402, "message": "Insufficient quota for Gemini API", "status": "FAILED_PRECONDITION"}}],
        )
        code, message = _extract_error_code_and_message(resp_402)
        self.assertEqual(code, "402")
        self.assertEqual(message, "Insufficient quota for Gemini API")

        mock_post.return_value = resp_402
        with patch.dict(os.environ, {"GEMINI_API_KEY": "gem_secret"}, clear=True):
            ok, err_code = call_llm(
                {
                    "model": "gemini-3.1-flash-lite",
                    "provider": "gemini",
                    "messages": [{"role": "user", "content": [{"type": "text", "text": "hi"}]}],
                }
            )
        self.assertFalse(ok)
        self.assertEqual(err_code, "402")
        mock_sleep.assert_not_called()

        # List-wrapped 400 context-length message should also map to context_length_exceeded
        mock_post.return_value = _make_response(
            400,
            [{"error": {"code": 400, "message": "Request has too many tokens for model"}}],
        )
        with patch.dict(os.environ, {"GEMINI_API_KEY": "gem_secret"}, clear=True):
            ok_ctx, err_ctx = call_llm(
                {
                    "model": "gemini-3.1-flash-lite",
                    "provider": "gemini",
                    "messages": [{"role": "user", "content": [{"type": "text", "text": "hi"}]}],
                }
            )
        self.assertFalse(ok_ctx)
        self.assertEqual(err_ctx, "context_length_exceeded")


class TestGeminiBenchmarkAndCore14(unittest.TestCase):
    def test_benchmark_task_gemini_contract(self):
        expected_ep = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
        self.assertIn("gemini", bt.CLOUD_PROVIDERS)
        self.assertEqual(bt.DEFAULT_PROVIDER_BASE_URLS["gemini"], expected_ep)
        self.assertEqual(bt.PROVIDER_API_KEY_ENVS["gemini"], ("GEMINI_API_KEY", "GOOGLE_API_KEY"))
        self.assertEqual(bt.validate_endpoint(expected_ep + "/", "gemini"), expected_ep)

        with patch.dict(os.environ, {"GEMINI_API_KEY": "gem_env_key"}, clear=True):
            cfg = bt._resolve_provider_config("gemini", "gemini/gemini-3.1-flash-lite", None, {})
        self.assertEqual(cfg["mode"], "benchmark-live")
        self.assertEqual(cfg["resolved_model"], "gemini-3.1-flash-lite")
        self.assertEqual(cfg["endpoint"], expected_ep)
        self.assertEqual(cfg["api_key"], "gem_env_key")

        with patch.dict(os.environ, {"GOOGLE_API_KEY": "goog_env_key"}, clear=True):
            cfg_goog = bt._resolve_provider_config("gemini", "gemini-3.1-flash-lite", None, {})
        self.assertEqual(cfg_goog["api_key"], "goog_env_key")

    def test_run_benchmark_task_scales_psql_timeout_for_full15_statement_timeout(self):
        examples_jsonl = Path(__file__).resolve().parents[1] / "examples" / "jabuti.jsonl"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dictionary = root / "dicionario_dados_Jabuti.pdf"
            dictionary.write_bytes(b"%PDF-1.4 sample")
            bundle = root / "bundle"
            bt.stage_benchmark(examples_jsonl, dictionary, bundle, instances="0")

            handoff = root / "handoff"
            mnt_dir = root / "mnt"
            mnt_dir.mkdir()
            for name in bt.REAL_RESOURCES:
                shutil.copyfile(bundle / "local_jabuti_000" / name, mnt_dir / name)

            snap = {
                "pair_id": str(uuid4()),
                "archive_sha256": "a" * 64,
                "source_revision": "rev-001",
                "restore_profile": "full15",
                "restore_log_sha256": "b" * 64,
                "cluster_id": "12345",
                "server_version_num": "160015",
                "schema_fingerprint": "c" * 64,
            }
            cfg = {
                "host": "127.0.0.1",
                "port": 55432,
                "password": "secret",
                "llm_api_key": "gem_test_key",
                "snapshot": snap,
            }
            mock_env = MagicMock()
            mock_env.mnt_dir = str(mnt_dir)
            mock_env.shell.sql_history = []
            mock_agent = MagicMock()
            mock_agent.system_message = "sys"
            mock_agent.t_llm_ms = 1.0
            mock_agent.t_db_ms = 1.0
            mock_agent.tokens_prompt = 10
            mock_agent.tokens_completion = 5
            mock_agent.tokens_total = 15
            mock_agent.llm_retries = 0
            mock_agent.get_trajectory.return_value = {"Task": "q", "system_message": "sys", "trajectory": []}

            def _fake_run():
                (mnt_dir / "chosen.csv").write_text("col\n1\n", encoding="utf-8")
                return True, "chosen.csv"

            mock_agent.run.side_effect = _fake_run

            with patch.object(bt, "connection_config", return_value=cfg), \
                 patch.object(bt, "LiveActivityEnvironment", return_value=mock_env) as env_cls, \
                 patch.object(bt, "PromptAgent", return_value=mock_agent) as agent_cls:
                code = bt.run_benchmark_task(
                    task_id="local_jabuti_000",
                    model="gemini-3.1-flash-lite",
                    provider="gemini",
                    bundle_dir=bundle,
                    handoff_dir=handoff,
                    statement_timeout_ms=60000,
                )
            self.assertEqual(code, 0)
            self.assertEqual(
                agent_cls.call_args.kwargs["base_url"],
                "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
            )
            self.assertEqual(agent_cls.call_args.kwargs["api_key"], "gem_test_key")
            self.assertEqual(env_cls.call_args.kwargs["psql_timeout_s"], 75)
            self.assertEqual(env_cls.call_args.kwargs["statement_timeout_ms"], 60000)
            receipt = json.loads((handoff / "local_jabuti_000" / "receipt.json").read_text(encoding="utf-8"))
            self.assertEqual(receipt["parameters"]["psql_timeout_s"], 75)

    def test_generate_dag_with_provider_gemini_and_psql_timeout_s(self):
        self.assertIn("gemini", gen.ALLOWED_BENCHMARK_PROVIDERS)
        tasks = [{"instance_id": "local_jabuti_000"}, {"instance_id": "local_jabuti_001"}]
        dag = gen.build_benchmark_dag(
            tasks=tasks,
            prediction_image="pred:v1",
            evaluation_image="eval:v1",
            sql_config_path="/etc/jabuti/sql.json",
            model="gemini/gemini-3.1-flash-lite",
            provider="gemini",
        )
        argv = shlex.split(dag["spec"]["activities"][0]["run"])
        self.assertEqual(argv[argv.index("--provider") + 1], "gemini")
        self.assertEqual(argv[argv.index("--model") + 1], "gemini/gemini-3.1-flash-lite")
        self.assertNotIn("--base_url", argv)
        self.assertNotIn("--psql_timeout_s", argv)

        with tempfile.TemporaryDirectory() as tmp:
            out_yaml = Path(tmp) / "gemini.yaml"
            rc = gen.main([
                "--benchmark-dag",
                "--instances", "0-1",
                "--prediction-image", "pred:v1",
                "--evaluation-image", "eval:v1",
                "--sql-config-path", "/etc/jabuti/sql.json",
                "--model", "gemini-3.1-flash-lite",
                "--provider", "gemini",
                "--statement-timeout-ms", "60000",
                "--psql-timeout-s", "75",
                "--output_yaml", str(out_yaml),
            ])
            self.assertEqual(rc, 0)
            yaml_text = out_yaml.read_text(encoding="utf-8")
            self.assertIn("--provider gemini", yaml_text)
            self.assertIn("--psql_timeout_s 75", yaml_text)
            self.assertNotIn("--base_url", yaml_text)

            bad_rc = gen.main(["--psql-timeout-s", "75", "--output_yaml", str(out_yaml)])
            self.assertEqual(bad_rc, 1)

    def test_filter_tasks_core14_returns_54_non_stock_tasks(self):
        examples_jsonl = Path(__file__).resolve().parents[1] / "examples" / "jabuti.jsonl"
        all_tasks = gen.load_jabuti_tasks(str(examples_jsonl))
        self.assertEqual(len(all_tasks), 69)

        core_tasks = gen.filter_tasks(all_tasks, "core14")
        core_upper = gen.filter_tasks(all_tasks, " CORE14 ")
        self.assertEqual(len(core_tasks), 54)
        self.assertEqual([t["instance_id"] for t in core_tasks], [t["instance_id"] for t in core_upper])

        for t in core_tasks:
            sql_lower = (t.get("gold_sql") or "").lower()
            self.assertNotIn("instituicao_estoca_produto", sql_lower)
            self.assertNotIn("mv_estoque_mais_recente", sql_lower)

        with tempfile.TemporaryDirectory() as tmp:
            out_yaml = Path(tmp) / "core14.yaml"
            rc = gen.main([
                "--benchmark-dag",
                "--instances", "core14",
                "--prediction-image", "pred:v1",
                "--evaluation-image", "eval:v1",
                "--sql-config-path", "/etc/jabuti/sql.json",
                "--model", "gemini-3.1-flash-lite",
                "--provider", "gemini",
                "--output_yaml", str(out_yaml),
            ])
            self.assertEqual(rc, 0)
            yaml_text = out_yaml.read_text(encoding="utf-8")
            self.assertEqual(yaml_text.count("- name: predict-local_jabuti_"), 54)
            self.assertNotIn("predict-local_jabuti_009", yaml_text)
            self.assertNotIn("predict-local_jabuti_068", yaml_text)


class TestDecodingTransportAndAgentForwarding(unittest.TestCase):
    def _ok_response(self, model="o3-mini"):
        return _make_response(
            200,
            {
                "model": model,
                "system_fingerprint": "fp_dec",
                "choices": [{"message": {"content": 'Thought: done\nAction: Terminate(output="result.csv")'}}],
                "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30},
            },
        )

    @patch("spider_agent.agent.models.requests.post")
    def test_temperature_zero_preserved_and_meta_request_params_recorded(self, mock_post):
        mock_post.return_value = self._ok_response("llama-3.3-70b-versatile")

        ok, _ = call_llm(
            {
                "model": "groq/llama-3.3-70b-versatile",
                "api_key": "gsk_test",
                "messages": [{"role": "user", "content": [{"type": "text", "text": "SELECT 1"}]}],
                "temperature": 0.0,
                "top_p": 0.9,
                "max_tokens": 2500,
            }
        )

        self.assertTrue(ok)
        sent_json = mock_post.call_args.kwargs["json"]
        self.assertIn("temperature", sent_json)
        self.assertEqual(sent_json["temperature"], 0.0)
        self.assertEqual(sent_json["top_p"], 0.9)
        self.assertEqual(sent_json["max_tokens"], 2500)
        self.assertNotIn("max_completion_tokens", sent_json)

        meta = get_last_llm_meta()
        self.assertEqual(
            meta["request_params"],
            {"temperature": 0.0, "top_p": 0.9, "max_tokens": 2500},
        )

    @patch("spider_agent.agent.models.requests.post")
    def test_explicit_none_omits_decoding_keys_from_wire_body(self, mock_post):
        mock_post.return_value = self._ok_response("o3-mini")

        ok, _ = call_llm(
            {
                "model": "openai/o3-mini",
                "api_key": "sk_test",
                "messages": [{"role": "user", "content": [{"type": "text", "text": "hi"}]}],
                "temperature": None,
                "top_p": None,
                "max_tokens": None,
            }
        )

        self.assertTrue(ok)
        sent_json = mock_post.call_args.kwargs["json"]
        self.assertNotIn("temperature", sent_json)
        self.assertNotIn("top_p", sent_json)
        self.assertNotIn("max_tokens", sent_json)
        self.assertNotIn("max_completion_tokens", sent_json)
        self.assertEqual(get_last_llm_meta()["request_params"], {})

    @patch("spider_agent.agent.models.requests.post")
    def test_max_completion_tokens_param_for_o3_mini_and_gpt5(self, mock_post):
        for model_id in ("o3-mini", "gpt-5"):
            with self.subTest(model=model_id):
                mock_post.reset_mock()
                mock_post.return_value = self._ok_response(model_id)

                ok, _ = call_llm(
                    {
                        "model": f"openai/{model_id}",
                        "api_key": "sk_test",
                        "messages": [{"role": "user", "content": [{"type": "text", "text": "hi"}]}],
                        "temperature": None,
                        "top_p": None,
                        "max_tokens": 8192,
                        "max_tokens_param": "max_completion_tokens",
                    }
                )

                self.assertTrue(ok)
                sent_json = mock_post.call_args.kwargs["json"]
                self.assertEqual(sent_json["max_completion_tokens"], 8192)
                self.assertNotIn("max_tokens", sent_json)
                self.assertNotIn("temperature", sent_json)
                self.assertNotIn("top_p", sent_json)
                self.assertEqual(
                    get_last_llm_meta()["request_params"],
                    {"max_completion_tokens": 8192},
                )

    @patch("spider_agent.agent.models.requests.post")
    def test_legacy_o1_fallback_vs_explicit_max_tokens_param(self, mock_post):
        # 1. Legacy o1 without max_tokens_param and without max_tokens -> 10000
        mock_post.return_value = self._ok_response("o1-preview")
        with self.assertLogs("api-llms", level="WARNING"):
            ok1, _ = call_llm(
                {
                    "model": "openai/o1-preview",
                    "api_key": "sk_test",
                    "messages": [{"role": "user", "content": [{"type": "text", "text": "hi"}]}],
                }
            )
        self.assertTrue(ok1)
        sent1 = mock_post.call_args.kwargs["json"]
        self.assertEqual(sent1["max_completion_tokens"], 10000)
        self.assertNotIn("max_tokens", sent1)
        self.assertNotIn("temperature", sent1)
        self.assertNotIn("top_p", sent1)
        self.assertEqual(get_last_llm_meta()["request_params"], {"max_completion_tokens": 10000})

        # 2. Legacy o1 without max_tokens_param but with max_tokens -> preserves caller max_tokens
        mock_post.reset_mock()
        mock_post.return_value = self._ok_response("o1-preview")
        with self.assertLogs("api-llms", level="WARNING"):
            ok2, _ = call_llm(
                {
                    "model": "openai/o1-preview",
                    "api_key": "sk_test",
                    "messages": [{"role": "user", "content": [{"type": "text", "text": "hi"}]}],
                    "max_tokens": 4096,
                    "temperature": 0.5,
                    "top_p": 0.9,
                }
            )
        self.assertTrue(ok2)
        sent2 = mock_post.call_args.kwargs["json"]
        self.assertEqual(sent2["max_completion_tokens"], 4096)
        self.assertNotIn("max_tokens", sent2)
        self.assertNotIn("temperature", sent2)
        self.assertNotIn("top_p", sent2)
        self.assertEqual(get_last_llm_meta()["request_params"], {"max_completion_tokens": 4096})

        # 2b. Legacy o1 with explicit max_tokens=None omits max_completion_tokens (does not inject 10000)
        mock_post.reset_mock()
        mock_post.return_value = self._ok_response("o1-preview")
        with self.assertLogs("api-llms", level="WARNING"):
            ok2b, _ = call_llm(
                {
                    "model": "openai/o1-preview",
                    "api_key": "sk_test",
                    "messages": [{"role": "user", "content": [{"type": "text", "text": "hi"}]}],
                    "max_tokens": None,
                }
            )
        self.assertTrue(ok2b)
        sent2b = mock_post.call_args.kwargs["json"]
        self.assertNotIn("max_completion_tokens", sent2b)
        self.assertNotIn("max_tokens", sent2b)
        self.assertNotIn("temperature", sent2b)
        self.assertNotIn("top_p", sent2b)
        self.assertEqual(get_last_llm_meta()["request_params"], {})

        # 3. Explicit max_tokens_param on o1 is honored without silent rewrite
        mock_post.reset_mock()
        mock_post.return_value = self._ok_response("o1-preview")
        ok3, _ = call_llm(
            {
                "model": "openai/o1-preview",
                "api_key": "sk_test",
                "messages": [{"role": "user", "content": [{"type": "text", "text": "hi"}]}],
                "max_tokens": 2048,
                "max_tokens_param": "max_completion_tokens",
                "temperature": 1.0,
                "top_p": None,
            }
        )
        self.assertTrue(ok3)
        sent3 = mock_post.call_args.kwargs["json"]
        self.assertEqual(sent3["max_completion_tokens"], 2048)
        self.assertEqual(sent3["temperature"], 1.0)
        self.assertNotIn("top_p", sent3)
        self.assertNotIn("max_tokens", sent3)
        self.assertEqual(
            get_last_llm_meta()["request_params"],
            {"temperature": 1.0, "max_completion_tokens": 2048},
        )

    @patch("spider_agent.agent.models.requests.post")
    def test_invalid_max_tokens_param_raises_before_http(self, mock_post):
        with self.assertRaises(ValueError):
            call_llm(
                {
                    "model": "openai/o3-mini",
                    "api_key": "sk_test",
                    "messages": [{"role": "user", "content": [{"type": "text", "text": "hi"}]}],
                    "max_tokens": 4096,
                    "max_tokens_param": "max_output_tokens",
                }
            )
        mock_post.assert_not_called()

    @patch("spider_agent.agent.models.requests.post")
    def test_prompt_agent_forwards_decoding_params_and_max_tokens_param(self, mock_post):
        mock_post.return_value = self._ok_response("o3-mini")
        mock_env = MagicMock()
        mock_env.task_config = {
            "instance_id": "test_decoding_agent",
            "question": "Count records.",
            "type": "PostgreSQL",
        }
        agent = PromptAgent(
            model="o3-mini",
            provider="openai",
            api_key="sk_test",
            temperature=0.0,
            top_p=None,
            max_tokens=4096,
            max_tokens_param="max_completion_tokens",
            max_steps=5,
        )
        agent.set_env_and_task(mock_env)

        response, action = agent.predict("Observation: start")

        self.assertIn("Terminate", response)
        self.assertIsNotNone(action)
        sent_json = mock_post.call_args.kwargs["json"]
        self.assertEqual(sent_json["temperature"], 0.0)
        self.assertNotIn("top_p", sent_json)
        self.assertEqual(sent_json["max_completion_tokens"], 4096)
        self.assertNotIn("max_tokens", sent_json)
        self.assertEqual(
            agent.last_llm_meta["request_params"],
            {"temperature": 0.0, "max_completion_tokens": 4096},
        )


if __name__ == "__main__":
    unittest.main()
