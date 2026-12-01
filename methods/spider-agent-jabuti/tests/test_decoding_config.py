import builtins
import json
import math
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

_PACKAGE_ROOT = str(Path(__file__).resolve().parents[1])
if _PACKAGE_ROOT not in sys.path:
    sys.path.insert(0, _PACKAGE_ROOT)

from spider_agent.agent.decoding_config import (
    DEFAULT_MAX_TOKENS,
    DEFAULT_MAX_TOKENS_PARAM,
    DEFAULT_TEMPERATURE,
    DEFAULT_TOP_P,
    SCHEMA_VERSION,
    UNSET,
    DecodingConfig,
    format_cli_optional_value,
    load_model_config_file,
    parse_optional_max_tokens,
    parse_optional_temperature,
    parse_optional_top_p,
    resolve_decoding_config,
    validate_max_tokens_param,
)


EXAMPLE_YAML = Path(__file__).resolve().parents[1] / "configs" / "model_params.example.yaml"


class TestDecodingParsers(unittest.TestCase):
    def test_decoding_config_dataclass_defaults_and_immutability(self):
        cfg = DecodingConfig()
        self.assertEqual(cfg.temperature, DEFAULT_TEMPERATURE)
        self.assertEqual(cfg.top_p, DEFAULT_TOP_P)
        self.assertEqual(cfg.max_tokens, DEFAULT_MAX_TOKENS)
        self.assertEqual(cfg.max_tokens_param, DEFAULT_MAX_TOKENS_PARAM)
        self.assertEqual(
            cfg.to_dict(),
            {
                "temperature": 0.5,
                "top_p": 0.9,
                "max_tokens": 2500,
                "max_tokens_param": "max_tokens",
            },
        )
        with self.assertRaises(Exception):
            cfg.temperature = 0.0  # type: ignore[misc]

    def test_parse_optional_temperature_valid_cases(self):
        self.assertIsNone(parse_optional_temperature(None))
        self.assertIsNone(parse_optional_temperature("none"))
        self.assertIsNone(parse_optional_temperature("  NONE  "))
        self.assertEqual(parse_optional_temperature(0), 0.0)
        self.assertIsInstance(parse_optional_temperature(0), float)
        self.assertEqual(parse_optional_temperature(0.0), 0.0)
        self.assertEqual(parse_optional_temperature(-0.0), 0.0)
        self.assertEqual(parse_optional_temperature("0.0"), 0.0)
        self.assertEqual(parse_optional_temperature(" 0.5 "), 0.5)
        self.assertEqual(parse_optional_temperature(2), 2.0)
        self.assertEqual(parse_optional_temperature("2.0"), 2.0)

    def test_parse_optional_temperature_invalid_cases(self):
        for bad in (
            True,
            False,
            -0.01,
            2.01,
            "-0.1",
            "2.5",
            float("nan"),
            float("inf"),
            float("-inf"),
            "nan",
            "inf",
            "-inf",
            "",
            "   ",
            "abc",
            [],
            {},
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    parse_optional_temperature(bad)

    def test_parse_optional_top_p_valid_cases(self):
        self.assertIsNone(parse_optional_top_p(None))
        self.assertIsNone(parse_optional_top_p("none"))
        self.assertIsNone(parse_optional_top_p(" None "))
        self.assertEqual(parse_optional_top_p(0.001), 0.001)
        self.assertEqual(parse_optional_top_p(1), 1.0)
        self.assertIsInstance(parse_optional_top_p(1), float)
        self.assertEqual(parse_optional_top_p("0.9"), 0.9)
        self.assertEqual(parse_optional_top_p("1.0"), 1.0)

    def test_parse_optional_top_p_invalid_cases(self):
        for bad in (
            True,
            False,
            0,
            0.0,
            "0",
            "0.0",
            -0.5,
            1.01,
            "1.5",
            float("nan"),
            float("inf"),
            float("-inf"),
            "nan",
            "inf",
            "",
            "abc",
            [],
            {},
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    parse_optional_top_p(bad)

    def test_parse_optional_max_tokens_valid_cases(self):
        self.assertIsNone(parse_optional_max_tokens(None))
        self.assertIsNone(parse_optional_max_tokens("none"))
        self.assertIsNone(parse_optional_max_tokens(" NONE "))
        self.assertEqual(parse_optional_max_tokens(1), 1)
        self.assertEqual(parse_optional_max_tokens(2500), 2500)
        self.assertEqual(parse_optional_max_tokens("8192"), 8192)
        self.assertEqual(parse_optional_max_tokens(" +4096 "), 4096)

    def test_parse_optional_max_tokens_invalid_cases(self):
        for bad in (
            True,
            False,
            0,
            -1,
            "0",
            "-10",
            2500.0,
            2500.5,
            "2500.5",
            "2500.0",
            "1e3",
            "٢٥٠٠",
            "١٢٣",
            "",
            "   ",
            "abc",
            [],
            {},
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    parse_optional_max_tokens(bad)

    def test_validate_max_tokens_param(self):
        self.assertEqual(validate_max_tokens_param("max_tokens"), "max_tokens")
        self.assertEqual(validate_max_tokens_param("  max_completion_tokens "), "max_completion_tokens")
        for bad in (None, "", "max_output_tokens", "none", 123, True, []):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    validate_max_tokens_param(bad)

    def test_format_cli_optional_value(self):
        self.assertEqual(format_cli_optional_value(None), "none")
        self.assertEqual(format_cli_optional_value(0.0), "0.0")
        self.assertEqual(format_cli_optional_value(0.5), "0.5")
        self.assertEqual(format_cli_optional_value(8192), "8192")


class TestModelConfigFileLoader(unittest.TestCase):
    def test_load_example_yaml_and_resolve_all_entries(self):
        self.assertTrue(EXAMPLE_YAML.is_file(), f"Missing example YAML: {EXAMPLE_YAML}")
        loaded = load_model_config_file(EXAMPLE_YAML)
        self.assertEqual(loaded["schema_version"], SCHEMA_VERSION)
        self.assertEqual(
            loaded["defaults"],
            {
                "temperature": 0.5,
                "top_p": 0.9,
                "max_tokens": 2500,
                "max_tokens_param": "max_tokens",
            },
        )
        expected_models = {
            "gemini/gemini-3.1-flash-lite",
            "gemini/gemini-3.5-flash-lite",
            "openai/o3-mini",
            "openrouter/anthropic/claude-sonnet-4",
            "groq/llama-3.3-70b-versatile",
            "ollama/qwen2.5-coder:32b",
        }
        self.assertEqual(set(loaded["models"].keys()), expected_models)

        cfg_gemini31, src_gemini31 = resolve_decoding_config(
            "gemini", "gemini-3.1-flash-lite", config_path=EXAMPLE_YAML
        )
        self.assertEqual(cfg_gemini31, DecodingConfig(0.2, 0.95, 8192, "max_tokens"))
        self.assertEqual(src_gemini31["temperature"], "model-config:gemini/gemini-3.1-flash-lite")
        self.assertEqual(src_gemini31["max_tokens_param"], "model-config:defaults")

        cfg_gemini, src_gemini = resolve_decoding_config(
            "gemini", "gemini-3.5-flash-lite", config_path=EXAMPLE_YAML
        )
        self.assertEqual(cfg_gemini, DecodingConfig(0.5, 0.9, 8192, "max_tokens"))
        self.assertEqual(src_gemini["max_tokens"], "model-config:gemini/gemini-3.5-flash-lite")
        self.assertEqual(src_gemini["temperature"], "model-config:defaults")

        cfg_o3, src_o3 = resolve_decoding_config("openai", "o3-mini", config_path=EXAMPLE_YAML)
        self.assertEqual(cfg_o3, DecodingConfig(None, None, 8192, "max_completion_tokens"))
        self.assertEqual(src_o3["max_tokens_param"], "model-config:openai/o3-mini")

        cfg_or, src_or = resolve_decoding_config(
            "openrouter", "anthropic/claude-sonnet-4", config_path=EXAMPLE_YAML
        )
        self.assertEqual(cfg_or, DecodingConfig(0.2, None, 4096, "max_tokens"))
        self.assertEqual(src_or["top_p"], "model-config:openrouter/anthropic/claude-sonnet-4")

        cfg_groq, _ = resolve_decoding_config(
            "groq", "llama-3.3-70b-versatile", config_path=EXAMPLE_YAML
        )
        self.assertEqual(cfg_groq.temperature, 0.0)

        cfg_ollama, _ = resolve_decoding_config(
            "ollama", "qwen2.5-coder:32b", config_path=EXAMPLE_YAML
        )
        self.assertEqual(cfg_ollama.temperature, 0.0)

    def test_load_json_and_yml_configs(self):
        with tempfile.TemporaryDirectory() as tmp:
            json_path = Path(tmp) / "params.json"
            json_path.write_text(
                json.dumps(
                    {
                        "schema_version": SCHEMA_VERSION,
                        "defaults": {"temperature": 0.0, "top_p": None},
                        "models": {
                            "openai/gpt-5": {
                                "max_tokens": 4096,
                                "max_tokens_param": "max_completion_tokens",
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            loaded_json = load_model_config_file(json_path)
            self.assertEqual(loaded_json["defaults"], {"temperature": 0.0, "top_p": None})
            self.assertEqual(
                loaded_json["models"]["openai/gpt-5"],
                {"max_tokens": 4096, "max_tokens_param": "max_completion_tokens"},
            )

            yml_path = Path(tmp) / "params.yml"
            yml_path.write_text("defaults:\n  max_tokens: 1024\n", encoding="utf-8")
            loaded_yml = load_model_config_file(yml_path)
            self.assertEqual(loaded_yml["schema_version"], SCHEMA_VERSION)
            self.assertEqual(loaded_yml["defaults"], {"max_tokens": 1024})
            self.assertEqual(loaded_yml["models"], {})

    def test_rejects_symlinks_non_regular_files_and_bad_extensions(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            real_file = root / "real.json"
            real_file.write_text("{}", encoding="utf-8")

            link_path = root / "link.json"
            os.symlink(real_file, link_path)
            with self.assertRaises(ValueError):
                load_model_config_file(link_path)

            broken_link = root / "broken.json"
            os.symlink(root / "does_not_exist.json", broken_link)
            with self.assertRaises(ValueError):
                load_model_config_file(broken_link)

            subdir = root / "dir.json"
            subdir.mkdir()
            with self.assertRaises(ValueError):
                load_model_config_file(subdir)

            with self.assertRaises(FileNotFoundError):
                load_model_config_file(root / "missing.json")

            bad_ext = root / "config.toml"
            bad_ext.write_text("", encoding="utf-8")
            with self.assertRaises(ValueError):
                load_model_config_file(bad_ext)

    def test_rejects_typos_bad_schema_and_eagerly_validates_all_models(self):
        invalid_payloads = [
            ("unknown_top_key", {"model": {"openai/gpt-4o": {"temperature": 0.2}}}),
            ("bad_schema_version", {"schema_version": "jabuti-model-config-v99"}),
            ("non_dict_defaults", {"defaults": ["temperature"]}),
            ("null_defaults", {"defaults": None}),
            ("unknown_param_in_defaults", {"defaults": {"temp": 0.2}}),
            ("disallowed_max_memory_length", {"defaults": {"max_memory_length": 10}}),
            ("null_max_tokens_param_in_defaults", {"defaults": {"max_tokens_param": None}}),
            ("non_dict_models", {"models": ["openai/gpt-4o"]}),
            ("empty_model_key", {"models": {"   ": {"temperature": 0.1}}}),
            ("unknown_param_in_unmatched_model", {
                "models": {
                    "openai/gpt-4o": {"temperature": 0.1},
                    "other/bad-model": {"max_output_tokens": 1000},
                }
            }),
            ("null_max_tokens_param_in_model", {
                "models": {"openai/o3-mini": {"max_tokens_param": None}}
            }),
            ("invalid_range_in_unmatched_model", {
                "models": {
                    "openai/gpt-4o": {"temperature": 0.1},
                    "other/bad-model": {"top_p": 0.0},
                }
            }),
        ]

        with tempfile.TemporaryDirectory() as tmp:
            for name, content in invalid_payloads:
                with self.subTest(case=name):
                    p = Path(tmp) / f"{name}.json"
                    p.write_text(json.dumps(content), encoding="utf-8")
                    with self.assertRaises(ValueError):
                        load_model_config_file(p)

            non_dict_root = Path(tmp) / "list_root.json"
            non_dict_root.write_text("[1, 2, 3]", encoding="utf-8")
            with self.assertRaises(ValueError):
                load_model_config_file(non_dict_root)

            bad_json = Path(tmp) / "broken.json"
            bad_json.write_text("{not valid json", encoding="utf-8")
            with self.assertRaises(ValueError):
                load_model_config_file(bad_json)

            bad_yaml = Path(tmp) / "broken.yaml"
            bad_yaml.write_text("models:\n  - [unclosed\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                load_model_config_file(bad_yaml)

    def test_yaml_loader_clear_error_when_pyyaml_missing(self):
        real_import = builtins.__import__

        def _fake_import(name, *args, **kwargs):
            if name == "yaml":
                raise ImportError("No module named 'yaml'")
            return real_import(name, *args, **kwargs)

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "cfg.yaml"
            p.write_text("defaults:\n  temperature: 0.2\n", encoding="utf-8")
            with patch("builtins.__import__", side_effect=_fake_import):
                with self.assertRaises(RuntimeError) as ctx:
                    load_model_config_file(p)
            self.assertIn("PyYAML", str(ctx.exception))


class TestResolveDecodingConfig(unittest.TestCase):
    def test_builtin_defaults_when_nothing_specified(self):
        cfg, sources = resolve_decoding_config("gemini", "gemini-3.5-flash-lite")
        self.assertEqual(
            cfg,
            DecodingConfig(
                temperature=DEFAULT_TEMPERATURE,
                top_p=DEFAULT_TOP_P,
                max_tokens=DEFAULT_MAX_TOKENS,
                max_tokens_param=DEFAULT_MAX_TOKENS_PARAM,
            ),
        )
        self.assertEqual(
            sources,
            {
                "temperature": "default",
                "top_p": "default",
                "max_tokens": "default",
                "max_tokens_param": "default",
            },
        )

    def test_full_per_field_precedence_and_cli_zero_and_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "cfg.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "schema_version": SCHEMA_VERSION,
                        "defaults": {
                            "temperature": 0.7,
                            "top_p": 0.85,
                        },
                        "models": {
                            "openai/o3-mini": {
                                "temperature": 0.3,
                                "max_tokens": 8192,
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )

            cfg, sources = resolve_decoding_config(
                "openai",
                "o3-mini",
                cli_temperature="0.0",
                cli_top_p="none",
                config_path=cfg_path,
            )
            self.assertEqual(cfg.temperature, 0.0)
            self.assertIsNone(cfg.top_p)
            self.assertEqual(cfg.max_tokens, 8192)
            self.assertEqual(cfg.max_tokens_param, "max_tokens")
            self.assertEqual(
                sources,
                {
                    "temperature": "cli",
                    "top_p": "cli",
                    "max_tokens": "model-config:openai/o3-mini",
                    "max_tokens_param": "default",
                },
            )

            # Without CLI overrides, model entry beats defaults, defaults beats builtin
            cfg2, sources2 = resolve_decoding_config("openai", "o3-mini", config_path=cfg_path)
            self.assertEqual(cfg2, DecodingConfig(0.3, 0.85, 8192, "max_tokens"))
            self.assertEqual(
                sources2,
                {
                    "temperature": "model-config:openai/o3-mini",
                    "top_p": "model-config:defaults",
                    "max_tokens": "model-config:openai/o3-mini",
                    "max_tokens_param": "default",
                },
            )

    def test_candidate_key_specificity_and_prefix_handling(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "keys.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "models": {
                            "gemini/gemini-3.5-flash-lite": {"max_tokens": 8192},
                            "gemini-3.5-flash-lite": {"max_tokens": 4096},
                            "openrouter/anthropic/claude-sonnet-4": {"max_tokens": 6000},
                            "anthropic/claude-sonnet-4": {"max_tokens": 3000},
                            "ollama/qwen2.5-coder:32b": {"max_tokens": 5000},
                            "local/alt-model": {"max_tokens": 1111},
                            "bare-only-model": {"max_tokens": 2222},
                        }
                    }
                ),
                encoding="utf-8",
            )

            # Provider-qualified beats bare key
            cfg, src = resolve_decoding_config("gemini", "gemini-3.5-flash-lite", config_path=cfg_path)
            self.assertEqual(cfg.max_tokens, 8192)
            self.assertEqual(src["max_tokens"], "model-config:gemini/gemini-3.5-flash-lite")

            # Redundant own prefix matches provider-qualified key
            cfg, src = resolve_decoding_config("gemini", "gemini/gemini-3.5-flash-lite", config_path=cfg_path)
            self.assertEqual(cfg.max_tokens, 8192)
            self.assertEqual(src["max_tokens"], "model-config:gemini/gemini-3.5-flash-lite")

            # Foreign vendor prefix preserved under openrouter
            cfg, src = resolve_decoding_config("openrouter", "anthropic/claude-sonnet-4", config_path=cfg_path)
            self.assertEqual(cfg.max_tokens, 6000)
            self.assertEqual(src["max_tokens"], "model-config:openrouter/anthropic/claude-sonnet-4")

            # OpenRouter with own prefix + foreign prefix
            cfg, src = resolve_decoding_config(
                "openrouter", "openrouter/anthropic/claude-sonnet-4", config_path=cfg_path
            )
            self.assertEqual(cfg.max_tokens, 6000)
            self.assertEqual(src["max_tokens"], "model-config:openrouter/anthropic/claude-sonnet-4")

            # Ollama alias prefixes ("local/", "vllm/") resolve to "ollama/<stripped>" first
            cfg, src = resolve_decoding_config("ollama", "local/qwen2.5-coder:32b", config_path=cfg_path)
            self.assertEqual(cfg.max_tokens, 5000)
            self.assertEqual(src["max_tokens"], "model-config:ollama/qwen2.5-coder:32b")

            cfg, src = resolve_decoding_config("ollama", "vllm/qwen2.5-coder:32b", config_path=cfg_path)
            self.assertEqual(cfg.max_tokens, 5000)
            self.assertEqual(src["max_tokens"], "model-config:ollama/qwen2.5-coder:32b")

            # Fallback to original "local/<stripped>" when "ollama/<stripped>" absent
            cfg, src = resolve_decoding_config("ollama", "local/alt-model", config_path=cfg_path)
            self.assertEqual(cfg.max_tokens, 1111)
            self.assertEqual(src["max_tokens"], "model-config:local/alt-model")

            # Fallback to bare model key when provider-qualified key absent
            cfg, src = resolve_decoding_config("gemini", "gemini/bare-only-model", config_path=cfg_path)
            self.assertEqual(cfg.max_tokens, 2222)
            self.assertEqual(src["max_tokens"], "model-config:bare-only-model")

            # Case-insensitive provider matches lowercase provider-qualified key
            cfg, src = resolve_decoding_config("OpenAI", "o3-mini", config_path=EXAMPLE_YAML)
            self.assertEqual(cfg, DecodingConfig(None, None, 8192, "max_completion_tokens"))
            self.assertEqual(src["max_tokens_param"], "model-config:openai/o3-mini")

            cfg, src = resolve_decoding_config("Gemini", "Gemini/gemini-3.5-flash-lite", config_path=cfg_path)
            self.assertEqual(cfg.max_tokens, 8192)
            self.assertEqual(src["max_tokens"], "model-config:gemini/gemini-3.5-flash-lite")


if __name__ == "__main__":
    unittest.main()
