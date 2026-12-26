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
    if not path.is_file():
        return {}
    return parse_env_text(path.read_text(encoding="utf-8"))


def parse_env_text(text: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in text.splitlines():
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


MEMORY_KEYS = {
    "forgejo": ("FORGE_MEMORY_FORGEJO_BYTES", "1073741824"),
    "woodpecker": ("FORGE_MEMORY_WOODPECKER_BYTES", "536870912"),
    "agent": ("FORGE_MEMORY_AGENT_BYTES", "1610612736"),
}
MIN_MEMORY_BYTES = 64 * 1024 * 1024
MAX_MEMORY_BYTES = 1024 * 1024 * 1024 * 1024
MIN_PORT = 1024
MAX_PORT = 65535
PORT_KEYS = {
    "forgejo": ("FORGE_FORGEJO_PORT", "8010"),
    "woodpecker": ("FORGE_WOODPECKER_PORT", "8011"),
    "grpc": ("FORGE_GRPC_PORT", "8012"),
    "forgejo_tailnet": ("FORGE_FORGEJO_TAILNET_PORT", "8220"),
    "woodpecker_tailnet": ("FORGE_WOODPECKER_TAILNET_PORT", "8221"),
    "grpc_tailnet": ("FORGE_GRPC_TAILNET_PORT", "8222"),
}


def port_settings(config: dict[str, str] | None = None) -> dict[str, int]:
    if config is None:
        config = load_env()
    values: dict[str, int] = {}
    owners: dict[str, str] = {}
    for slot, (key, default) in PORT_KEYS.items():
        raw = str(config_value(config, key, default)).strip()
        if not raw.isdigit():
            raise ValueError(f"{key} must be a port number (integer), got {raw!r}")
        value = int(raw)
        if value < MIN_PORT:
            raise ValueError(f"{key}={value} is below {MIN_PORT}; privileged ports are not allowed")
        if value > MAX_PORT:
            raise ValueError(f"{key}={value} is above the highest port {MAX_PORT}")
        if value in owners:
            other_key = PORT_KEYS[owners[value]][0]
            raise ValueError(
                f"port settings must be distinct: {other_key} and {key} are both {value}"
            )
        owners[value] = slot
        values[slot] = value
    return values


def memory_limit_bytes(config: dict[str, str] | None, role: str) -> int:
    if config is None:
        config = load_env()
    key, default = MEMORY_KEYS[role]
    raw = str(config_value(config, key, default)).strip()
    if not raw.isdigit():
        raise ValueError(f"{key} must be an integer number of bytes, got {raw!r}")
    value = int(raw)
    if value < MIN_MEMORY_BYTES:
        raise ValueError(
            f"{key}={value} is below the minimum of {MIN_MEMORY_BYTES} bytes (64 MiB) "
            f"required to run {role}"
        )
    if value > MAX_MEMORY_BYTES:
        raise ValueError(
            f"{key}={value} is above the maximum of {MAX_MEMORY_BYTES} bytes (1 TiB) "
            f"allowed for {role}"
        )
    return value


def memory_limits(config: dict[str, str] | None = None) -> dict[str, int]:
    if config is None:
        config = load_env()
    return {role: memory_limit_bytes(config, role) for role in MEMORY_KEYS}
