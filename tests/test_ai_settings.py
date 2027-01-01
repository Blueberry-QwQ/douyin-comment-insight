from __future__ import annotations

import json
import shutil
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import app as app_module
from app import create_app
from douyin_insight import ai, task_ai
from douyin_insight.ai import AIUnavailable
from douyin_insight.ai_settings import (
    AISettingsError,
    ai_settings_status,
    clear_ai_settings,
    load_saved_ai_config,
    save_ai_settings,
)
from douyin_insight.config import DB_PATH, ROOT
from douyin_insight.database import connect


LOCAL_HEADER = {"X-DOU-PULSE-LOCAL": "1"}
UI_KEY = "sk-test-ui-config-not-a-real-key"


@pytest.fixture()
def ai_env(tmp_path, monkeypatch):
    for key in ("AI_API_BASE", "AI_API_KEY", "AI_MODEL"):
        monkeypatch.delenv(key, raising=False)
    path = tmp_path / "ai-settings.json"
    monkeypatch.setenv("DOUYIN_AI_SETTINGS_FILE", str(path))
    return path


def test_ui_settings_override_environment_and_status_hides_key(ai_env, monkeypatch):
    monkeypatch.setenv("AI_API_BASE", "https://env.example/v1")
    monkeypatch.setenv("AI_API_KEY", "env-secret-not-for-ui")
    monkeypatch.setenv("AI_MODEL", "env-model")
    env_status = ai_settings_status()
    assert env_status["source"] == "environment"
    assert env_status["configured"] is True
    assert "env-secret-not-for-ui" not in json.dumps(env_status, ensure_ascii=False)

    status = save_ai_settings(
        {
            "base": "https://api.example.com/v1/",
            "api_key": UI_KEY,
            "model": "my-model",
        }
    )
    assert status["source"] == "local"
    assert status["configured"] is True
    assert status["local_base"] == "https://api.example.com/v1"
    assert status["local_model"] == "my-model"
    assert status["local_key_set"] is True
    assert status["key_set"] is True
    assert status["local_saved_at"]
    assert UI_KEY not in json.dumps(status, ensure_ascii=False)
    assert UI_KEY not in json.dumps(ai_settings_status(), ensure_ascii=False)

    config = ai.ai_config()
    assert config["source"] == "local"
    assert config["base"] == "https://api.example.com/v1"
    assert config["key"] == UI_KEY
    assert config["model"] == "my-model"
    assert ai_env.is_file()
    assert load_saved_ai_config()["key"] == UI_KEY


def test_blank_key_keeps_saved_key_and_clear_falls_back(ai_env, monkeypatch):
    save_ai_settings(
        {"base": "https://first.example/v1", "api_key": UI_KEY, "model": "m1"}
    )
    status = save_ai_settings(
        {"base": "https://second.example/v1", "api_key": "", "model": "m2"}
    )
    assert status["source"] == "local"
    assert status["local_model"] == "m2"
    assert ai.ai_config()["key"] == UI_KEY

    monkeypatch.setenv("AI_API_BASE", "https://env.example/v1")
    monkeypatch.setenv("AI_API_KEY", "env-key-fallback")
    monkeypatch.setenv("AI_MODEL", "env-model")
    cleared = clear_ai_settings()
    assert cleared["source"] == "environment"
    assert cleared["configured"] is True
    assert not ai_env.exists()
    assert ai.ai_config()["base"] == "https://env.example/v1"
    assert ai.ai_config()["key"] == "env-key-fallback"


def test_ai_settings_validation_and_project_path_guard(ai_env, monkeypatch):
    with pytest.raises(AISettingsError):
        save_ai_settings(
            {"base": "https://api.example.com/v1", "api_key": "", "model": "m"}
        )
    with pytest.raises(AISettingsError):
        save_ai_settings(
            {"base": "ftp://api.example.com/v1", "api_key": "x", "model": "m"}
        )
    with pytest.raises(AISettingsError):
        save_ai_settings(
            {"base": "https://user:pass@api.example.com/v1", "api_key": "x", "model": "m"}
        )
    with pytest.raises(AISettingsError):
        save_ai_settings(
            {"base": "https://api.example.com/v1", "api_key": "x", "model": ""}
        )

    inside_project = ROOT / "ai-settings-should-not-exist.json"
    monkeypatch.setenv("DOUYIN_AI_SETTINGS_FILE", str(inside_project))
    with pytest.raises(AISettingsError):
        save_ai_settings(
            {"base": "https://api.example.com/v1", "api_key": "x", "model": "m"}
        )
    assert not inside_project.exists()
    status = ai_settings_status()
    assert status["settings_file_safe"] is False
    assert status["source"] == "none"


def test_ai_config_api_requires_local_request_and_masks_key(ai_env, tmp_path):
    application = create_app(DB_PATH, task_dir=tmp_path / "tasks")
    application.config.update(TESTING=True)
    client = application.test_client()

    status = client.get("/api/ai/config")
    assert status.status_code == 200
    assert status.get_json()["ai"]["configured"] is False

    denied = client.post(
        "/api/ai/config",
        json={"base": "https://api.example.com/v1", "api_key": UI_KEY, "model": "m"},
    )
    assert denied.status_code == 403
    assert not ai_env.exists()
    denied_test = client.post("/api/ai/config/test")
    assert denied_test.status_code == 403

    saved = client.post(
        "/api/ai/config",
        headers=LOCAL_HEADER,
        json={"base": "https://api.example.com/v1", "api_key": UI_KEY, "model": "m"},
    )
    assert saved.status_code == 200
    payload = saved.get_json()["ai"]
    assert payload["source"] == "local"
    assert payload["configured"] is True
    assert UI_KEY not in json.dumps(payload, ensure_ascii=False)
    assert UI_KEY not in saved.get_data(as_text=True)

    remote = client.get(
        "/api/ai/config",
        environ_overrides={"REMOTE_ADDR": "192.0.2.10"},
    )
    assert remote.status_code == 403
    remote_generate = client.post(
        "/api/insights/generate",
        json={"category": "美食"},
        environ_overrides={"REMOTE_ADDR": "192.0.2.10"},
    )
    assert remote_generate.status_code == 403
    bad_generate = client.post(
        "/api/insights/generate",
        data="not-json",
        content_type="text/plain",
    )
    assert bad_generate.status_code == 415

    cleared = client.post("/api/ai/config/clear", headers=LOCAL_HEADER)
    assert cleared.status_code == 200
    assert cleared.get_json()["ai"]["local_configured"] is False
    assert not ai_env.exists()


def test_ai_connection_test_reports_success_and_provider_failure(ai_env, tmp_path, monkeypatch):
    save_ai_settings(
        {"base": "https://api.example.com/v1", "api_key": UI_KEY, "model": "test-model"}
    )
    application = create_app(DB_PATH, task_dir=tmp_path / "tasks")
    application.config.update(TESTING=True)
    client = application.test_client()
    captured = {}

    def fake_call(system, user):
        captured.update({"system": system, "user": user})
        return "OK"

    monkeypatch.setattr(app_module, "call_llm", fake_call)
    response = client.post("/api/ai/config/test", headers=LOCAL_HEADER)
    assert response.status_code == 200
    body = response.get_json()
    assert body["ok"] is True
    assert body["reply"] == "OK"
    assert body["model"] == "test-model"
    assert "连接成功" in body["message"]
    assert UI_KEY not in json.dumps(body, ensure_ascii=False)
    assert "OK" in captured["user"]

    def failed_call(_system, _user):
        raise AIUnavailable("provider unavailable")

    monkeypatch.setattr(app_module, "call_llm", failed_call)
    failed = client.post("/api/ai/config/test", headers=LOCAL_HEADER)
    assert failed.status_code == 400
    assert "连接测试失败" in failed.get_json()["error"]
    assert UI_KEY not in failed.get_data(as_text=True)


def test_saved_ui_settings_drive_real_http_call(ai_env):
    baseline_copy = ai_env.parent / "baseline-copy.db"
    shutil.copy2(DB_PATH, baseline_copy)
    seen: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802 - BaseHTTPRequestHandler API
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length) or b"{}")
            messages = payload.get("messages") or []
            user_message = messages[-1].get("content", "") if messages else ""
            seen.append(
                {
                    "path": self.path,
                    "authorization": self.headers.get("Authorization"),
                    "model": payload.get("model"),
                }
            )
            if "请只回复两个字母" in user_message:
                content = "OK"
            else:
                content = json.dumps(
                    {
                        "headline": "本地模拟模型的任务解读",
                        "summary": "模拟接口返回的任务摘要。",
                        "key_findings": ["模拟接口已调用"],
                        "sentiment_insight": "模拟情绪观察。",
                        "content_insight": "模拟内容观察。",
                        "recommendations": ["验证真实服务商。"],
                        "cautions": ["当前为本地模拟响应。"],
                        "quotes": [],
                    },
                    ensure_ascii=False,
                )
            body = json.dumps(
                {"choices": [{"message": {"content": content}}]}
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, _format, *_args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        save_ai_settings(
            {
                "base": f"http://127.0.0.1:{port}/v1",
                "api_key": UI_KEY,
                "model": "local-mock-model",
            }
        )
        assert ai.call_llm("system prompt", "请只回复两个字母：OK") == "OK"
        connection = connect(baseline_copy)
        try:
            insight = task_ai.generate_task_insight(
                connection,
                label="界面配置联调",
                allow_online=True,
            )
        finally:
            connection.close()
        assert insight["source"] == "llm_api"
        assert insight["model"] == "local-mock-model"
        assert insight["payload"]["headline"] == "本地模拟模型的任务解读"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)

    assert len(seen) == 2
    assert all(item["path"] == "/v1/chat/completions" for item in seen)
    assert all(item["authorization"] == f"Bearer {UI_KEY}" for item in seen)
    assert all(item["model"] == "local-mock-model" for item in seen)
