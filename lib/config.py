import os
from pathlib import Path
import yaml

from lib.characters import CHARACTER_NAMES_DEFAULTS

PROJECT_ROOT = Path(__file__).parent.parent
DEFAULT_CONFIG = str(PROJECT_ROOT / "config.yaml")
EXAMPLE_CONFIG = PROJECT_ROOT / "config.yaml.example"

LLM_DEFAULTS = {
    "max_tokens": 4096,
    "batch_size": 20,
    "max_batch_chars": 6000,
    "max_concurrent": 5,
    "max_retries": 3,
    "max_fallback_items": 0,
    "timeout": 180,
    "reasoning_effort": "medium",
    "skip_changed": True,
}

PATHS_DEFAULTS = {
    "cache_dir": "cache",
    "server_cache": "cache/server",
    "mod_cache": "cache/mod",
    "nightly_mod_cache": "cache/nightly",
    "output": "output",
}

GITHUB_DEFAULTS = {
    "owner": "chinosk6",
    "repo": "GakumasTranslationData",
    "use_nightly": True,
    "nightly_url": "https://github.com/huochai67/gkm_tl/releases/download/nightly/GakumasTranslationData.zip",
}

# Octo version = PlatformBase + EnvOffset + octoVersion (distinct from manifest revision):
#   705100 = 700100 (Win/DMM) + 5000 (Prd) + 0 (octoVersion)
# `version` and `api_key_seed` are paired per platform (octoVersion may increment on major updates):
#   Win/DMM 705100 <-> x5HFaJCJywDyuButLM0f | Android 205100 <-> eSquJySjayO5OLLVgdTd
OCTO_DEFAULTS = {
    "app_id": 400,
    "client_secret": "0jv0wsohnnsigttbfigushbtl3a8m7l5",
    "version": "705100",
    "url": "https://api.asset.game-gakuen-idolmaster.jp/",
    "api_key_seed": "x5HFaJCJywDyuButLM0f",
    "cache_key": "9d8dfd7b1371612846f7ba44e01af160",
    "cache_iv": "1c6e6f9255c0e5412712f4010225e378",
    "data_path": "cache/octo",
    "verify_ssl": True,
}

MASTER_DEFAULTS = {
    "refresh_token": "",
    "app_version": "",
}

def _parse_bool(value: str) -> bool:
    normalized = value.strip().lower()
    if normalized in ("1", "true", "yes", "on"):
        return True
    if normalized in ("0", "false", "no", "off"):
        return False
    raise ValueError(f"expected a boolean, got {value!r}")


def reasoning_effort(value: str | None) -> str:
    if value is None:
        return LLM_DEFAULTS["reasoning_effort"]
    normalized = value.strip().lower() if isinstance(value, str) else ""
    if normalized not in {"minimal", "low", "medium", "high"}:
        raise ValueError("llm.reasoning_effort must be minimal, low, medium or high")
    return normalized


_ENV_TO_LLM = {
    "LLM_BASE_URL": ("base_url", str),
    "LLM_API_KEY": ("api_key", str),
    "LLM_MODEL": ("model", str),
    "LLM_MAX_TOKENS": ("max_tokens", int),
    "LLM_BATCH_SIZE": ("batch_size", int),
    "LLM_MAX_BATCH_CHARS": ("max_batch_chars", int),
    "LLM_MAX_CONCURRENT": ("max_concurrent", int),
    "LLM_MAX_RETRIES": ("max_retries", int),
    "LLM_MAX_FALLBACK_ITEMS": ("max_fallback_items", int),
    "LLM_TIMEOUT": ("timeout", int),
    "LLM_REASONING_EFFORT": ("reasoning_effort", str),
    "LLM_SKIP_CHANGED": ("skip_changed", _parse_bool),
}

_ENV_TO_PATHS = {
    "PATHS_CACHE_DIR": ("cache_dir", str),
    "PATHS_SERVER_CACHE": ("server_cache", str),
    "PATHS_MOD_CACHE": ("mod_cache", str),
    "PATHS_NIGHTLY_MOD_CACHE": ("nightly_mod_cache", str),
    "PATHS_OUTPUT": ("output", str),
}

_ENV_TO_GITHUB = {
    "GITHUB_OWNER": ("owner", str),
    "GITHUB_REPO": ("repo", str),
    "GITHUB_USE_NIGHTLY": ("use_nightly", _parse_bool),
    "GITHUB_NIGHTLY_URL": ("nightly_url", str),
}

_ENV_TO_OCTO = {
    "OCTO_APP_ID": ("app_id", int),
    "OCTO_CLIENT_SECRET": ("client_secret", str),
    "OCTO_VERSION": ("version", str),
    "OCTO_URL": ("url", str),
    "OCTO_API_KEY_SEED": ("api_key_seed", str),
    "OCTO_CACHE_KEY": ("cache_key", str),
    "OCTO_CACHE_IV": ("cache_iv", str),
    "OCTO_DATA_PATH": ("data_path", str),
    "OCTO_VERIFY_SSL": ("verify_ssl", _parse_bool),
}

_ENV_TO_MASTER = {
    "MASTER_REFRESH_TOKEN": ("refresh_token", str),
    "MASTER_APP_VERSION": ("app_version", str),
}
_YAML_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


def _apply_env_overrides(section: dict, mapping: dict[str, tuple[str, callable]]) -> None:
    for env_key, (cfg_key, cast) in mapping.items():
        val = os.environ.get(env_key)
        if val is not None:
            try:
                section[cfg_key] = cast(val)
            except ValueError as exc:
                raise ValueError(f"Invalid value for {env_key}: {val!r}") from exc


def _load_yaml_file(path: Path) -> dict:
    return yaml.load(path.read_text(encoding="utf-8"), Loader=_YAML_LOADER) or {}


def load_config(path: str | None = None) -> dict:
    explicit = path is not None
    target = Path(path or os.environ.get("CONFIG_PATH", DEFAULT_CONFIG))
    if target.exists():
        cfg = _load_yaml_file(target)
    elif explicit or "CONFIG_PATH" in os.environ:
        raise FileNotFoundError(f"Config file not found: {target}")
    elif EXAMPLE_CONFIG.exists():
        cfg = _load_yaml_file(EXAMPLE_CONFIG)
    else:
        cfg = {}

    char_names = dict(CHARACTER_NAMES_DEFAULTS)
    char_names.update(cfg.get("character_names") or {})
    cfg["character_names"] = char_names

    llm = cfg.get("llm") or {}
    cfg["llm"] = llm
    _apply_env_overrides(llm, _ENV_TO_LLM)
    llm["reasoning_effort"] = reasoning_effort(llm.get("reasoning_effort"))
    for key, default in LLM_DEFAULTS.items():
        llm.setdefault(key, default)

    paths = cfg.get("paths") or {}
    cfg["paths"] = paths
    _apply_env_overrides(paths, _ENV_TO_PATHS)
    if "cache_dir" not in paths and "server_cache" in paths:
        paths["cache_dir"] = str(Path(paths["server_cache"]).parent)
    for key, default in PATHS_DEFAULTS.items():
        paths.setdefault(key, default)
    github = cfg.get("github") or {}
    cfg["github"] = github
    _apply_env_overrides(github, _ENV_TO_GITHUB)
    for key, default in GITHUB_DEFAULTS.items():
        github.setdefault(key, default)

    octo = cfg.get("octo") or {}
    cfg["octo"] = octo
    _apply_env_overrides(octo, _ENV_TO_OCTO)
    for key, default in OCTO_DEFAULTS.items():
        octo.setdefault(key, default)

    master = cfg.get("master") or {}
    cfg["master"] = master
    _apply_env_overrides(master, _ENV_TO_MASTER)
    for key, default in MASTER_DEFAULTS.items():
        master.setdefault(key, default)

    return cfg


def resolve_paths(config: dict) -> dict[str, Path]:
    """Resolve configured runtime paths relative to the project root."""
    configured = config.get("paths", {})
    paths: dict[str, Path] = {}
    for key, default in PATHS_DEFAULTS.items():
        if key == "cache_dir" and "cache_dir" not in configured and "server_cache" in configured:
            raw = Path(configured["server_cache"]).parent
        else:
            raw = Path(configured.get(key, default))
        paths[key] = raw if raw.is_absolute() else PROJECT_ROOT / raw
    return paths


def get_cache_dir(paths: dict[str, Path]) -> Path:
    """Return explicit cache_dir from a resolved paths mapping."""
    if "cache_dir" in paths:
        return paths["cache_dir"]
    return paths["server_cache"].parent

def validate_llm_config(config: dict) -> None:
    """Raise a clear error before a translation request lacks connection settings."""
    llm = config.get("llm", {})
    missing = [key for key in ("base_url", "api_key", "model") if not llm.get(key)]
    if missing:
        raise ValueError(
            "Missing required LLM configuration: "
            f"{', '.join(missing)}. Set them in config.yaml or via LLM_* environment variables."
        )
