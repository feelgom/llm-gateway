"""Read operator settings without exporting them to unrelated child processes."""

import os
from pathlib import Path

from dotenv import dotenv_values

ENV_FILE = Path(__file__).resolve().parents[3] / ".env"


def env_value(name: str, default: str = "") -> str:
    """Prefer an explicitly supplied process value, including an empty value."""
    if name in os.environ:
        return os.environ[name]
    return dotenv_values(ENV_FILE, interpolate=False).get(name) or default


def required_env(name: str) -> str:
    """Report only the missing setting name, never its value."""
    value = env_value(name)
    if not value.strip():
        msg = f"missing_environment:{name}"
        raise ValueError(msg)
    return value
