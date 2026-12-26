"""Shared settings reader for the Forgejo/Woodpecker setup scripts."""
from __future__ import annotations

import os
from pathlib import Path

DEFAULT_ENV_FILE = "/etc/forge/forge.env"
DEFAULT_MIN_FREE_BYTES = "536870912"


def load_env(path: Path | str | None = None) -> dict[str, str]:
    if path is None:
        path = Path(os.environ.get("FORGE_ENV_FILE", DEFAULT_ENV_FILE))
    else:
        path = Path(path)
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        values[key.strip()] = val.strip()
    return values


def config_value(config: dict[str, str], key: str, default: str = "") -> str:
    return os.environ.get(key, config.get(key, default))


def min_free_bytes(config: dict[str, str] | None = None) -> int:
    if config is None:
        config = load_env()
    raw = config_value(config, "FORGE_MIN_FREE_BYTES", DEFAULT_MIN_FREE_BYTES)
    if not str(raw).isdigit():
        raise ValueError("FORGE_MIN_FREE_BYTES must be an integer")
    return int(raw)
