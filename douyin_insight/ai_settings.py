"""Local user-supplied AI provider configuration.

The optional API key is stored only in the current user's application-data
directory, outside the project tree. Status helpers never return the key.
"""

from __future__ import annotations

import json
import os
import sys
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .config import ROOT

MAX_SETTINGS_BYTES = 20_000


class AISettingsError(ValueError):
    """The local AI interface configuration is invalid."""


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _is_within(child: Path, parent: Path) -> bool:
    try:
        child_key = os.path.normcase(str(child))
        parent_key = os.path.normcase(str(parent))
        return os.path.commonpath([child_key, parent_key]) == parent_key
    except (ValueError, OSError):
        return False


def default_ai_settings_path() -> Path:
    override = os.getenv("DOUYIN_AI_SETTINGS_FILE", "").strip()
    if override:
        return Path(override).expanduser()
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        return base / "douyin-comment-insight" / "ai-settings.json"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "douyin-comment-insight" / "ai-settings.json"
    base = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))
    return base / "douyin-comment-insight" / "ai-settings.json"


def ai_settings_path() -> Path:
    path = default_ai_settings_path().resolve(strict=False)
    if path.exists() and path.is_dir():
        raise AISettingsError("AI 配置路径是一个目录，无法保存配置文件。")
    if _is_within(path, ROOT.resolve()):
        raise AISettingsError(
            "AI 接口配置文件必须放在项目目录之外，避免密钥被 Git 或压缩包带入。"
        )
    return path


def _clean_text(value: Any, label: str, *, maximum: int) -> str:
    text = str(value or "").strip()
    if not text:
        raise AISettingsError(f"请填写 {label}。")
    if len(text) > maximum:
        raise AISettingsError(f"{label} 过长。")
    if "\r" in text or "\n" in text:
        raise AISettingsError(f"{label} 不能包含换行。")
    return text


def _validate_base(value: Any) -> str:
    text = _clean_text(value, "API Base", maximum=500)
    parsed = urlparse(text)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc or not parsed.hostname:
        raise AISettingsError("API Base 必须是 http:// 或 https:// 开头的完整地址。")
    if parsed.username or parsed.password:
        raise AISettingsError("API Base 中不要包含账号或密码。")
    if parsed.query or parsed.fragment:
        raise AISettingsError("API Base 不要包含查询参数或页面锚点。")
    return text.rstrip("/")


def _validate_model(value: Any) -> str:
    return _clean_text(value, "模型名称", maximum=200)


def _validate_key(value: Any) -> str:
    return _clean_text(value, "API Key", maximum=4096)


def _atomic_write_json(path: Path, payload: Any) -> None:
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        temporary.write_text(
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
            encoding="utf-8",
            newline="\n",
        )
        try:
            os.chmod(temporary, 0o600)
        except OSError:
            pass
        os.replace(temporary, path)
    finally:
        try:
            if temporary.exists():
                temporary.unlink()
        except OSError:
            pass


def env_ai_config() -> dict[str, str]:
    return {
        "base": os.getenv("AI_API_BASE", "").strip(),
        "key": os.getenv("AI_API_KEY", "").strip(),
        "model": os.getenv("AI_MODEL", "").strip(),
    }


def _is_complete(config: dict[str, str]) -> bool:
    return bool(config.get("base") and config.get("key") and config.get("model"))


def load_saved_ai_config() -> dict[str, Any] | None:
    """Load only a complete, valid local UI configuration."""
    try:
        path = ai_settings_path()
        if not path.is_file() or path.stat().st_size > MAX_SETTINGS_BYTES:
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None
        return {
            "base": _validate_base(data.get("base")),
            "key": _validate_key(data.get("api_key")),
            "model": _validate_model(data.get("model")),
            "saved_at": str(data.get("saved_at") or ""),
        }
    except (OSError, ValueError, TypeError):
        return None


def active_ai_config() -> dict[str, str]:
    """UI-saved settings override .env/environment settings."""
    saved = load_saved_ai_config()
    if saved:
        return {
            "base": saved["base"],
            "key": saved["key"],
            "model": saved["model"],
            "source": "local",
        }
    config = env_ai_config()
    config["source"] = "environment" if _is_complete(config) else "none"
    return config


def ai_settings_status() -> dict[str, Any]:
    """Return a status object that never contains the API key."""
    local = load_saved_ai_config()
    env = env_ai_config()
    env_configured = _is_complete(env)
    local_configured = local is not None
    if local:
        active = {
            "base": local["base"],
            "key": local["key"],
            "model": local["model"],
            "source": "local",
        }
    elif env_configured:
        active = {**env, "source": "environment"}
    else:
        active = {"base": env["base"], "key": "", "model": env["model"], "source": "none"}

    path_text = ""
    path_safe = True
    path_error = None
    try:
        path_text = str(ai_settings_path())
    except AISettingsError as exc:
        path_safe = False
        path_error = str(exc)

    return {
        "configured": _is_complete(active),
        "source": active["source"],
        "base": active["base"] if _is_complete(active) else "",
        "model": active["model"] if _is_complete(active) else "",
        "key_set": bool(active.get("key")),
        "local_configured": local_configured,
        "local_base": local["base"] if local else "",
        "local_model": local["model"] if local else "",
        "local_key_set": bool(local),
        "local_saved_at": local.get("saved_at") if local else None,
        "env_configured": env_configured,
        "env_base": env["base"] if env_configured else "",
        "env_model": env["model"] if env_configured else "",
        "settings_file": path_text,
        "settings_file_safe": path_safe,
        "settings_error": path_error,
    }


def save_ai_settings(payload: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise AISettingsError("请求体必须是 JSON 对象。")
    base = _validate_base(payload.get("base"))
    model = _validate_model(payload.get("model"))
    existing = load_saved_ai_config()
    supplied_key = str(payload.get("api_key") or "").strip()
    key = _validate_key(supplied_key or (existing or {}).get("key", ""))
    path = ai_settings_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write_json(
            path,
            {
                "version": 1,
                "base": base,
                "api_key": key,
                "model": model,
                "saved_at": _now(),
            },
        )
    except OSError as exc:
        raise AISettingsError("保存 AI 接口配置失败，请检查本机用户目录权限。") from exc
    return ai_settings_status()


def clear_ai_settings() -> dict[str, Any]:
    path = ai_settings_path()
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    except OSError as exc:
        raise AISettingsError("清除界面 AI 配置失败，请检查本机用户目录权限。") from exc
    return ai_settings_status()
