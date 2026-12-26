"""Shared settings reader for the Forgejo/Woodpecker setup scripts."""
from __future__ import annotations

import json
import os
from pathlib import Path
import time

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


PROCESS_RECORD_SCHEMA = "forge.process.v1"


def identity_path(pid_path: Path | str) -> Path:
    return Path(str(pid_path) + ".identity.json")


def process_identity(pid: int) -> dict | None:
    """Read live start time, user and command line for a process id."""
    try:
        stat_text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
        rparen = stat_text.rfind(")")
        if rparen < 0:
            return None
        fields = stat_text[rparen + 2:].split()
        start_time = fields[19]
        raw_cmd = Path(f"/proc/{pid}/cmdline").read_bytes()
        cmdline = [part.decode("utf-8", "replace") for part in raw_cmd.split(b"\0") if part != b""]
        uid = None
        for line in Path(f"/proc/{pid}/status").read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("Uid:"):
                parts = line.split()
                if len(parts) >= 2:
                    uid = int(parts[1])
                break
        if uid is None:
            uid = os.stat(f"/proc/{pid}").st_uid
    except (OSError, ValueError, IndexError):
        return None
    return {"pid": int(pid), "start_time": start_time, "uid": int(uid), "cmdline": cmdline}


def write_process_record(pid_path: Path | str, pid: int, role: str, kind: str, expected_uid: int | None = None, timeout: float = 2.0) -> bool:
    """Write the pid file and beside it the process identity captured at start."""
    pid_path = Path(pid_path)
    ident = None
    deadline = time.monotonic() + timeout
    last_key = None
    while True:
        ident = process_identity(pid)
        if ident is not None and ident["cmdline"] and (expected_uid is None or ident["uid"] == expected_uid):
            key = (ident["start_time"], ident["uid"], tuple(ident["cmdline"]))
            if key == last_key:
                break
            last_key = key
            time.sleep(0.02)
            continue
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.02)
    if time.monotonic() > deadline:
        return False
    record = dict(ident)
    record.update({"schema": PROCESS_RECORD_SCHEMA, "role": role, "kind": kind})
    ident_path = identity_path(pid_path)
    ident_path.parent.mkdir(parents=True, exist_ok=True)
    ident_tmp = ident_path.with_name(ident_path.name + ".tmp")
    ident_tmp.write_text(json.dumps(record, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(ident_tmp, 0o644)
    os.replace(ident_tmp, ident_path)
    pid_tmp = pid_path.with_name(pid_path.name + ".tmp")
    pid_tmp.write_text(str(pid) + "\n", encoding="utf-8")
    os.chmod(pid_tmp, 0o644)
    os.replace(pid_tmp, pid_path)
    return True


def read_process_record(pid_path: Path | str) -> tuple[int, dict] | None:
    pid_path = Path(pid_path)
    try:
        pid = int(pid_path.read_text(encoding="utf-8").strip().splitlines()[0])
    except (OSError, ValueError, IndexError):
        return None
    try:
        record = json.loads(identity_path(pid_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(record, dict) or record.get("schema") != PROCESS_RECORD_SCHEMA:
        return None
    if record.get("pid") != pid:
        return None
    return pid, record


def verified_pid(pid_path: Path | str, role: str | None = None, kind: str | None = None) -> int | None:
    """Return the pid only when the live process matches its written identity record."""
    found = read_process_record(pid_path)
    if found is None:
        return None
    pid, record = found
    if role is not None and record.get("role") != role:
        return None
    if kind is not None and record.get("kind") != kind:
        return None
    live = process_identity(pid)
    if live is None:
        return None
    if str(live["start_time"]) != str(record.get("start_time")):
        return None
    if live["uid"] != record.get("uid"):
        return None
    if live["cmdline"] != record.get("cmdline"):
        return None
    return pid


def remove_process_record(pid_path: Path | str) -> None:
    for path in (Path(pid_path), identity_path(pid_path)):
        try:
            path.unlink()
        except OSError:
            pass
