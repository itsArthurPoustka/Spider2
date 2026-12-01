"""Configurable LLM decoding parameter parsing, validation, and resolution.

Supports strict validation of optional decoding controls (temperature, top_p,
max_tokens, max_tokens_param), JSON/YAML model parameter config files
(`jabuti-model-config-v1`), and deterministic per-field precedence:

    CLI override > model-specific config entry > config defaults > built-in defaults
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import math
from pathlib import Path
import re
from typing import Any, Dict, List, Optional, Tuple, Union


UNSET: Any = object()
SCHEMA_VERSION = "jabuti-model-config-v1"

DEFAULT_TEMPERATURE: float = 0.5
DEFAULT_TOP_P: float = 0.9
DEFAULT_MAX_TOKENS: int = 2500
DEFAULT_MAX_TOKENS_PARAM: str = "max_tokens"

VALID_MAX_TOKENS_PARAMS = frozenset({"max_tokens", "max_completion_tokens"})
OMIT_SENTINEL_STR = "none"
ALLOWED_PARAM_KEYS = frozenset({"temperature", "top_p", "max_tokens", "max_tokens_param"})
ALLOWED_CONFIG_TOP_KEYS = frozenset({"schema_version", "defaults", "models"})

_INT_LITERAL_RE = re.compile(r"[+-]?[0-9]+")
_OLLAMA_PREFIX_ALIASES = frozenset({"ollama", "local", "vllm"})


@dataclass(frozen=True)
class DecodingConfig:
    """Resolved decoding parameters for an LLM invocation."""

    temperature: Optional[float] = DEFAULT_TEMPERATURE
    top_p: Optional[float] = DEFAULT_TOP_P
    max_tokens: Optional[int] = DEFAULT_MAX_TOKENS
    max_tokens_param: str = DEFAULT_MAX_TOKENS_PARAM

    def to_dict(self) -> Dict[str, Any]:
        return {
            "temperature": self.temperature,
            "top_p": self.top_p,
            "max_tokens": self.max_tokens,
            "max_tokens_param": self.max_tokens_param,
        }


def parse_optional_temperature(value: Any) -> Optional[float]:
    """Parse and validate an optional temperature in [0.0, 2.0].

    `None` or case-insensitive `"none"` returns `None` (explicit omit).
    """
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"temperature must be a number in [0.0, 2.0] or 'none', got bool: {value!r}")
    if isinstance(value, str):
        s = value.strip()
        if s.lower() == OMIT_SENTINEL_STR:
            return None
        if not s:
            raise ValueError("temperature must be a number in [0.0, 2.0] or 'none', got empty string")
        try:
            val = float(s)
        except ValueError as exc:
            raise ValueError(f"Invalid temperature value: {value!r}") from exc
    elif isinstance(value, (int, float)):
        val = float(value)
    else:
        raise ValueError(
            f"temperature must be a number in [0.0, 2.0] or 'none', got {type(value).__name__}: {value!r}"
        )

    if math.isnan(val) or math.isinf(val):
        raise ValueError(f"temperature must be finite, got {value!r}")
    if not (0.0 <= val <= 2.0):
        raise ValueError(f"temperature must be in [0.0, 2.0], got {val}")
    return 0.0 if val == 0.0 else float(val)


def parse_optional_top_p(value: Any) -> Optional[float]:
    """Parse and validate an optional top_p in (0.0, 1.0].

    `None` or case-insensitive `"none"` returns `None` (explicit omit).
    """
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"top_p must be a number in (0.0, 1.0] or 'none', got bool: {value!r}")
    if isinstance(value, str):
        s = value.strip()
        if s.lower() == OMIT_SENTINEL_STR:
            return None
        if not s:
            raise ValueError("top_p must be a number in (0.0, 1.0] or 'none', got empty string")
        try:
            val = float(s)
        except ValueError as exc:
            raise ValueError(f"Invalid top_p value: {value!r}") from exc
    elif isinstance(value, (int, float)):
        val = float(value)
    else:
        raise ValueError(
            f"top_p must be a number in (0.0, 1.0] or 'none', got {type(value).__name__}: {value!r}"
        )

    if math.isnan(val) or math.isinf(val):
        raise ValueError(f"top_p must be finite, got {value!r}")
    if not (0.0 < val <= 1.0):
        raise ValueError(f"top_p must be in (0.0, 1.0], got {val}")
    return float(val)


def parse_optional_max_tokens(value: Any) -> Optional[int]:
    """Parse and validate an optional positive integer max_tokens (>= 1).

    `None` or case-insensitive `"none"` returns `None` (explicit omit).
    Floats and non-integer strings are rejected.
    """
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"max_tokens must be an integer >= 1 or 'none', got bool: {value!r}")
    if isinstance(value, str):
        s = value.strip()
        if s.lower() == OMIT_SENTINEL_STR:
            return None
        if not _INT_LITERAL_RE.fullmatch(s):
            raise ValueError(f"max_tokens must be an integer literal >= 1 or 'none', got {value!r}")
        val = int(s)
    elif isinstance(value, int):
        val = int(value)
    else:
        raise ValueError(
            f"max_tokens must be an integer >= 1 or 'none', got {type(value).__name__}: {value!r}"
        )

    if val < 1:
        raise ValueError(f"max_tokens must be >= 1, got {val}")
    return val


def validate_max_tokens_param(value: Any) -> str:
    """Validate the OpenAI-compatible token limit parameter name."""
    if not isinstance(value, str):
        raise ValueError(
            f"max_tokens_param must be one of {sorted(VALID_MAX_TOKENS_PARAMS)}, "
            f"got {type(value).__name__}: {value!r}"
        )
    s = value.strip()
    if s not in VALID_MAX_TOKENS_PARAMS:
        raise ValueError(
            f"Invalid max_tokens_param {value!r}; expected one of {sorted(VALID_MAX_TOKENS_PARAMS)}"
        )
    return s


def format_cli_optional_value(value: Any) -> str:
    """Serialize an optional decoding parameter for CLI argv handoff."""
    return OMIT_SENTINEL_STR if value is None else str(value)


def _validate_param_mapping(mapping: Any, *, context: str) -> Dict[str, Any]:
    if not isinstance(mapping, dict):
        raise ValueError(f"{context} must be a mapping/object, got {type(mapping).__name__}")

    unknown_keys = set(mapping.keys()) - ALLOWED_PARAM_KEYS
    if unknown_keys:
        raise ValueError(
            f"Unknown decoding parameter key(s) in {context}: {sorted(map(str, unknown_keys))}. "
            f"Allowed keys: {sorted(ALLOWED_PARAM_KEYS)}"
        )

    normalized: Dict[str, Any] = {}
    if "temperature" in mapping:
        normalized["temperature"] = parse_optional_temperature(mapping["temperature"])
    if "top_p" in mapping:
        normalized["top_p"] = parse_optional_top_p(mapping["top_p"])
    if "max_tokens" in mapping:
        normalized["max_tokens"] = parse_optional_max_tokens(mapping["max_tokens"])
    if "max_tokens_param" in mapping:
        normalized["max_tokens_param"] = validate_max_tokens_param(mapping["max_tokens_param"])
    return normalized


def load_model_config_file(path: Union[str, Path]) -> Dict[str, Any]:
    """Load and eagerly validate a JSON or YAML model decoding config file."""
    p = Path(path)
    if p.is_symlink():
        raise ValueError(f"Model config path must not be a symlink: {p}")
    if not p.exists():
        raise FileNotFoundError(f"Model config file not found: {p}")
    if not p.is_file():
        raise ValueError(f"Model config path is not a regular file: {p}")

    suffix = p.suffix.lower()
    raw_text = p.read_text(encoding="utf-8")

    if suffix == ".json":
        try:
            data = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid JSON in model config {p}: {exc}") from exc
    elif suffix in (".yaml", ".yml"):
        try:
            import yaml
        except ImportError as exc:
            raise RuntimeError(
                "PyYAML is required to load YAML model config files (.yaml/.yml). "
                "Install PyYAML or use a .json config file."
            ) from exc
        try:
            data = yaml.safe_load(raw_text)
        except yaml.YAMLError as exc:
            raise ValueError(f"Invalid YAML in model config {p}: {exc}") from exc
    else:
        raise ValueError(
            f"Unsupported model config extension {suffix!r} for {p}; expected .json, .yaml, or .yml"
        )

    if not isinstance(data, dict):
        raise ValueError(f"Model config root in {p} must be a mapping/object, got {type(data).__name__}")

    unknown_top = set(data.keys()) - ALLOWED_CONFIG_TOP_KEYS
    if unknown_top:
        raise ValueError(
            f"Unknown top-level key(s) in model config {p}: {sorted(map(str, unknown_top))}. "
            f"Allowed keys: {sorted(ALLOWED_CONFIG_TOP_KEYS)}"
        )

    schema_version = SCHEMA_VERSION
    if "schema_version" in data:
        if data["schema_version"] != SCHEMA_VERSION:
            raise ValueError(
                f"Unsupported schema_version {data['schema_version']!r} in {p}; expected {SCHEMA_VERSION!r}"
            )
        schema_version = data["schema_version"]

    normalized_defaults: Dict[str, Any] = {}
    if "defaults" in data:
        normalized_defaults = _validate_param_mapping(data["defaults"], context="defaults")

    normalized_models: Dict[str, Dict[str, Any]] = {}
    if "models" in data:
        raw_models = data["models"]
        if not isinstance(raw_models, dict):
            raise ValueError(f"'models' in {p} must be a mapping/object, got {type(raw_models).__name__}")
        for model_key, model_params in raw_models.items():
            if not isinstance(model_key, str) or not model_key.strip():
                raise ValueError(f"Model key in {p} must be a non-empty string, got {model_key!r}")
            normalized_models[model_key] = _validate_param_mapping(
                model_params, context=f"models[{model_key!r}]"
            )

    return {
        "schema_version": schema_version,
        "defaults": normalized_defaults,
        "models": normalized_models,
    }


def _candidate_model_keys(provider: str, model: str) -> List[str]:
    prov = (provider or "").strip()
    prov_lower = prov.lower()
    raw_candidates: List[str] = []

    if "/" in model and prov:
        prefix, stripped = model.split("/", 1)
        prefix_lower = prefix.lower()
        is_own_prefix = prefix_lower == prov_lower or (
            prov_lower == "ollama" and prefix_lower in _OLLAMA_PREFIX_ALIASES
        )
        if is_own_prefix:
            raw_candidates.extend([f"{prov}/{stripped}", f"{prov_lower}/{stripped}", model, stripped])
        else:
            raw_candidates.extend([f"{prov}/{model}", f"{prov_lower}/{model}", model])
    elif prov:
        raw_candidates.extend([f"{prov}/{model}", f"{prov_lower}/{model}", model])
    else:
        raw_candidates.append(model)

    deduped: List[str] = []
    seen = set()
    for candidate in raw_candidates:
        if candidate and candidate not in seen:
            seen.add(candidate)
            deduped.append(candidate)
    return deduped


def resolve_decoding_config(
    provider: str,
    model: str,
    *,
    cli_temperature: Any = UNSET,
    cli_top_p: Any = UNSET,
    cli_max_tokens: Any = UNSET,
    cli_max_tokens_param: Any = UNSET,
    config_path: Optional[Union[str, Path]] = None,
) -> Tuple[DecodingConfig, Dict[str, str]]:
    """Resolve effective decoding parameters and per-field provenance sources.

    Precedence per field:
      1. Explicit CLI value (`cli_* is not UNSET`) -> `"cli"`
      2. First matching entry in config `models` -> `"model-config:<matched_key>"`
      3. Config `defaults` -> `"model-config:defaults"`
      4. Built-in default -> `"default"`
    """
    defaults_entry: Dict[str, Any] = {}
    matched_key: Optional[str] = None
    matched_entry: Optional[Dict[str, Any]] = None

    if config_path is not None:
        loaded = load_model_config_file(config_path)
        defaults_entry = loaded["defaults"]
        models_map = loaded["models"]
        for candidate in _candidate_model_keys(provider, model):
            if candidate in models_map:
                matched_key = candidate
                matched_entry = models_map[candidate]
                break

    field_specs = (
        ("temperature", cli_temperature, parse_optional_temperature, DEFAULT_TEMPERATURE),
        ("top_p", cli_top_p, parse_optional_top_p, DEFAULT_TOP_P),
        ("max_tokens", cli_max_tokens, parse_optional_max_tokens, DEFAULT_MAX_TOKENS),
        ("max_tokens_param", cli_max_tokens_param, validate_max_tokens_param, DEFAULT_MAX_TOKENS_PARAM),
    )

    resolved: Dict[str, Any] = {}
    sources: Dict[str, str] = {}

    for field_name, cli_val, parser, builtin_default in field_specs:
        if cli_val is not UNSET:
            resolved[field_name] = parser(cli_val)
            sources[field_name] = "cli"
        elif matched_entry is not None and field_name in matched_entry:
            resolved[field_name] = parser(matched_entry[field_name])
            sources[field_name] = f"model-config:{matched_key}"
        elif field_name in defaults_entry:
            resolved[field_name] = parser(defaults_entry[field_name])
            sources[field_name] = "model-config:defaults"
        else:
            resolved[field_name] = builtin_default
            sources[field_name] = "default"

    config = DecodingConfig(
        temperature=resolved["temperature"],
        top_p=resolved["top_p"],
        max_tokens=resolved["max_tokens"],
        max_tokens_param=resolved["max_tokens_param"],
    )
    return config, sources
