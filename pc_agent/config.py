"""Environment/settings for PC Agent.

Keeps the same environment variable names as the aical (`backend/config.py`)
implementation so existing DeepSeek / OpenGateway keys work unchanged.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

EFFORTS = ("none", "xlow", "low", "medium", "high")
DEFAULT_DEEPSEEK_BASE = "https://api.deepseek.com/v1"
DEFAULT_DEEPSEEK_MODEL = "deepseek-v4.1-flash"
DEFAULT_OPEN_GATEWAY_BASE = "https://apis.opengateway.ai/v1"
DEFAULT_OPEN_GATEWAY_MODEL = "deepseek/deepseek-v4.1-flash-eco"


def _is_real_secret(value: str) -> bool:
    text = (value or "").strip()
    if not text:
        return False
    low = text.lower()
    if low.startswith("your_") or low in {"changeme", "change_me", "sk-xxx", "xxx"}:
        return False
    return len(text) >= 8


def _as_bool(value: str | None, default: bool = True) -> bool:
    if value is None:
        return default
    return value.strip().lower() not in {"0", "false", "no", "off", ""}


def load_dotenv(paths: list[Path] | None = None) -> None:
    """Minimal .env loader (stdlib only). Existing environment variables win."""
    if paths is None:
        paths = [Path.cwd() / ".env", Path.home() / ".pc-agent" / ".env"]
    for path in paths:
        try:
            if not path.exists():
                continue
            for raw_line in path.read_text(encoding="utf-8", errors="replace").splitlines():
                line = raw_line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                if line.startswith("export "):
                    line = line[len("export ") :].strip()
                key, _, value = line.partition("=")
                key = key.strip()
                value = value.strip()
                if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
                    value = value[1:-1]
                if key and key not in os.environ:
                    os.environ[key] = value
        except OSError:
            continue


@dataclass
class Settings:
    deepseek_api_key: str = ""
    deepseek_base_url: str = DEFAULT_DEEPSEEK_BASE
    deepseek_model: str = DEFAULT_DEEPSEEK_MODEL
    agent_mode: str = "auto"
    effort: str = "low"
    hud: bool = True
    max_side: int = 768
    provider: str = "deepseek"
    extra: dict = field(default_factory=dict)

    @property
    def has_deepseek_key(self) -> bool:
        return _is_real_secret(self.deepseek_api_key)

    @property
    def live_planner_enabled(self) -> bool:
        return self.agent_mode != "mock" and self.has_deepseek_key

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None, *, load_env_files: bool = True) -> "Settings":
        if env is None:
            if load_env_files:
                load_dotenv()
            env = dict(os.environ)

        og_key = str(env.get("OPEN_GATEWAY_API_KEY", "")).strip()
        raw_base = str(env.get("DEEPSEEK_BASE_URL", "")).strip()
        raw_model = str(env.get("DEEPSEEK_MODEL", "")).strip()
        raw_ds_key = str(env.get("DEEPSEEK_API_KEY", "")).strip()

        if _is_real_secret(og_key):
            api_key = og_key
            base_url = raw_base or DEFAULT_OPEN_GATEWAY_BASE
            model = raw_model or DEFAULT_OPEN_GATEWAY_MODEL
        else:
            api_key = raw_ds_key
            base_url = raw_base or DEFAULT_DEEPSEEK_BASE
            model = raw_model or DEFAULT_DEEPSEEK_MODEL

        mode = str(env.get("AGENT_MODE", "auto")).strip().lower()
        if mode not in {"auto", "live", "mock"}:
            mode = "auto"

        effort = str(env.get("PC_AGENT_EFFORT", env.get("EFFORT", "low"))).strip().lower()
        if effort not in EFFORTS:
            effort = "low"

        try:
            max_side = int(env.get("PC_AGENT_MAX_SIDE", "768"))
        except ValueError:
            max_side = 768
        max_side = max(320, min(1600, max_side))

        return cls(
            deepseek_api_key=api_key,
            deepseek_base_url=base_url.rstrip("/"),
            deepseek_model=model,
            agent_mode=mode,
            effort=effort,
            hud=_as_bool(env.get("PC_AGENT_HUD"), True),
            max_side=max_side,
        )

    def as_public_dict(self) -> dict:
        """Safe to print: never includes the API key."""
        return {
            "provider": self.provider,
            "model": self.deepseek_model,
            "base_url": self.deepseek_base_url,
            "agent_mode": self.agent_mode,
            "configured": self.has_deepseek_key,
            "effort": self.effort,
            "hud": self.hud,
            "max_side": self.max_side,
        }
