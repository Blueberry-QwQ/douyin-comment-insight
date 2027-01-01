from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from app import create_app
from douyin_insight.config import DB_PATH


@pytest.fixture(scope="module", autouse=True)
def isolated_ai_settings(tmp_path_factory):
    previous = os.environ.get("DOUYIN_AI_SETTINGS_FILE")
    os.environ["DOUYIN_AI_SETTINGS_FILE"] = str(
        tmp_path_factory.mktemp("ai-settings") / "ai-settings.json"
    )
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop("DOUYIN_AI_SETTINGS_FILE", None)
        else:
            os.environ["DOUYIN_AI_SETTINGS_FILE"] = previous


@pytest.fixture(scope="module")
def app():
    if not DB_PATH.exists():
        pytest.skip("final SQLite data file is not built")
    application = create_app(DB_PATH)
    application.config.update(TESTING=True)
    return application


@pytest.fixture(scope="module")
def client(app):
    return app.test_client()


def test_health(client):
    response = client.get("/api/health")
    assert response.status_code == 200
    assert response.get_json()["ok"] is True


def test_dashboard_shape_and_counts(client):
    response = client.get("/api/dashboard")
    assert response.status_code == 200
    data = response.get_json()
    assert data["kpis"]["videos"] == 57
    assert data["kpis"]["comments"] == 546
    assert data["kpis"]["meaningful"] == 478
    assert len(data["sentiment"]) == 3
    assert len(data["hourly"]) == 24
    assert len(data["videos"]) == 57
    assert "topics" not in data
    assert data["meta"]["schema_version"] == "1.1"


def test_dashboard_category_filter(client):
    response = client.get("/api/dashboard?category=科技AI")
    assert response.status_code == 200
    data = response.get_json()
    assert data["kpis"]["videos"] == 8
    assert data["kpis"]["comments"] == 78
    # “领域情绪温度”始终展示全样本的领域对比，不随局部筛选变成单条柱子。
    assert len(data["categories"]) == 9


def test_dashboard_empty_filter_does_not_crash(client):
    response = client.get("/api/dashboard?start=2099-01-01")
    assert response.status_code == 200
    data = response.get_json()
    assert data["kpis"]["comments"] == 0
    assert data["kpis"]["videos"] == 0
    assert data["keywords"] == []


def test_comments_pagination_and_privacy(client):
    response = client.get("/api/comments?page=1&page_size=12&sort=latest")
    assert response.status_code == 200
    data = response.get_json()
    assert data["total"] == 546
    assert len(data["items"]) == 12
    assert data["pages"] == 46
    first = data["items"][0]
    assert {"cid", "video_id", "text_raw", "sentiment", "sentiment_score", "like_count", "created_at"} <= set(first)
    assert "user_hash" not in first
    assert "nickname" not in first


def test_comments_filters(client):
    response = client.get("/api/comments?category=科技AI&page=1&page_size=100")
    data = response.get_json()
    assert data["total"] == 78
    assert all(item["category"] == "科技AI" for item in data["items"])
    response = client.get("/api/comments?video_id=7476470597065657641&page_size=100")
    data = response.get_json()
    assert data["total"] == 10
    assert all(item["video_id"] == "7476470597065657641" for item in data["items"])
    response = client.get("/api/comments?q=AI&page_size=100")
    data = response.get_json()
    assert data["total"] > 0
    assert all("ai" in (item["text_raw"] + item["text_clean"]).lower() for item in data["items"])
    response = client.get("/api/comments?sentiment=negative&page_size=100")
    data = response.get_json()
    assert data["total"] > 0
    assert all(item["sentiment"] == "negative" for item in data["items"])


def test_insights_all_and_category(client):
    response = client.get("/api/insights")
    assert response.status_code == 200
    data = response.get_json()
    assert data["scope"] == "all"
    assert "headline" in data["payload"]
    assert data["payload"]["quotes"]
    response = client.get("/api/insights?category=科技AI")
    assert response.status_code == 200
    data = response.get_json()
    assert data["scope"] == "category:科技AI"
    assert "AI" in data["payload"]["headline"] or "AI" in data["payload"]["summary"]


def test_insights_video_falls_back_to_category_cache(client):
    response = client.get("/api/insights?video_id=7476470597065657641")
    assert response.status_code == 200
    data = response.get_json()
    assert data["scope"] == "category:美食"


def test_insight_generate_falls_back_to_cache_when_no_api(client, monkeypatch):
    monkeypatch.delenv("AI_API_KEY", raising=False)
    response = client.post(
        "/api/insights/generate",
        json={"category": "美食"},
    )
    assert response.status_code == 200
    data = response.get_json()
    assert data["scope"] == "category:美食"
    assert "notice" in data
    assert "预生成" in data["notice"]
    assert data["payload"]["quotes"]


def test_meta_and_404(client):
    response = client.get("/api/meta")
    assert response.status_code == 200
    assert response.get_json()["videos"] == "57"
    response = client.get("/api/not-a-real-route")
    assert response.status_code == 404
    assert response.get_json()["error"]
