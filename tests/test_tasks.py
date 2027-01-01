from __future__ import annotations

import time
import threading
import json
from pathlib import Path

import pytest

from app import create_app
from douyin_insight import collector
from douyin_insight.auth import DouyinAuthManager
from douyin_insight.config import DB_PATH
from douyin_insight.domain_pool import discover_domain_candidates, match_domain
from douyin_insight.database import connect
from douyin_insight import task_ai
from douyin_insight.task_analysis import build_task_database
from douyin_insight.tasks import TaskValidationError, normalize_options


LOCAL_HEADER = {"X-DOU-PULSE-LOCAL": "1"}


def _login_state() -> dict:
    return {
        "cookies": [
            {
                "name": "sessionid",
                "value": "unit-test-cookie-value-not-real",
                "domain": ".douyin.com",
                "path": "/",
                "httpOnly": True,
                "secure": True,
            }
        ],
        "origins": [],
    }


def _sign_in(auth: DouyinAuthManager) -> None:
    auth._capture_fn = lambda _event: _login_state()
    auth.start_login()
    deadline = time.time() + 5
    while time.time() < deadline:
        status = auth.status()
        if status["state"] == "saved" and not status["active"]:
            return
        time.sleep(0.02)
    raise AssertionError(f"login did not finish: {auth.status()}")


def _comment(cid: str, text: str, likes: int, created_at: str, *, reply: bool = False, parent: str = "") -> dict:
    return {
        "cid": cid,
        "text_raw": text,
        "like_count": likes,
        "reply_count": 0,
        "ip_label": "广东",
        "create_time": 0,
        "created_at": created_at,
        "user_hash": "hash" + cid,
        "is_author_digged": False,
        **({"parent_cid": parent} if reply else {}),
    }


def _record(video_id: str, *, replies: bool = False) -> dict:
    comments = [
        _comment(f"{video_id}-1", "这个内容太棒了，讲得很清楚", 100, "2026-01-01T10:00:00+08:00"),
        _comment(f"{video_id}-2", "请问这个具体怎么做，能不能再详细一点", 50, "2026-01-01T11:00:00+08:00"),
        _comment(f"{video_id}-3", "不太认同这个观点", 10, "2026-01-01T12:00:00+08:00"),
    ]
    if video_id.endswith("002"):
        comments = [
            _comment(f"{video_id}-1", "第二条视频也很优秀", 80, "2026-01-02T10:00:00+08:00"),
            _comment(f"{video_id}-2", "路过看看", 5, "2026-01-02T11:00:00+08:00"),
            _comment(f"{video_id}-3", "先收藏以后再看", 1, "2026-01-02T12:00:00+08:00"),
        ]
    replies = [
        _comment(f"{video_id}-r1", "同问，希望作者出教程", 7, "2026-01-01T11:30:00+08:00", reply=True, parent=f"{video_id}-2")
    ] if replies else []
    return {
        "video_id": video_id,
        "url": f"https://www.douyin.com/video/{video_id}",
        "title": f"测试视频 {video_id[-3:]}",
        "author": "测试作者",
        "author_follower_count": 1000,
        "publish_time": "2025-12-31T12:00:00+08:00",
        "duration_ms": 30000,
        "hashtags": ["测试"],
        "cover_url": None,
        "like_count": 1000 if video_id.endswith("001") else 200,
        "comment_count": 120,
        "share_count": 10,
        "collect_count": 20,
        "collected_at": "2026-01-01T12:00:00+08:00",
        "collection": {
            "pages_observed": 2,
            "page_meta": [{"page_index": 0, "response_count": 3}],
            "include_replies": replies,
        },
        "comments": comments,
        "replies": replies,
    }


def _wait_task(client, task_id: str, wanted: set[str], timeout: float = 12.0) -> dict:
    end = time.time() + timeout
    task = None
    while time.time() < end:
        response = client.get(f"/api/tasks/{task_id}")
        assert response.status_code == 200
        task = response.get_json()["task"]
        if task["status"] in wanted:
            return task
        time.sleep(0.05)
    raise AssertionError(f"task {task_id} did not reach {wanted}; last={task['status'] if task else None}")


@pytest.fixture()
def task_app(tmp_path, monkeypatch):
    monkeypatch.delenv("AI_API_BASE", raising=False)
    monkeypatch.delenv("AI_API_KEY", raising=False)
    monkeypatch.delenv("AI_MODEL", raising=False)
    monkeypatch.setenv("DOUYIN_AI_SETTINGS_FILE", str(tmp_path / "ai-settings.json"))
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    auth_manager = DouyinAuthManager(
        profile_dir=tmp_path / "douyin-login-profile",
        project_root=project_dir,
    )
    application = create_app(
        DB_PATH,
        task_dir=tmp_path / "tasks",
        auth_manager=auth_manager,
    )
    application.config.update(TESTING=True)
    manager = application.extensions["task_manager"]
    collected_records: dict[str, dict] = {}

    def fake_collect(ids, options, *, progress=None, cancel_event=None, storage_state=None):
        if progress:
            progress({"stage": "正在采集视频评论", "message": "测试采集", "current": 0, "total": len(ids)})
        records = [collected_records.get(vid) or _record(vid, replies=bool(options.get("include_replies"))) for vid in ids]
        if progress:
            progress({"stage": "正在采集视频评论", "message": "测试采集完成", "current": len(ids), "total": len(ids)})
        return {"records": records, "errors": [], "requested": len(ids), "completed": len(records)}

    manager.collect_fn = fake_collect

    def fake_discover(mode, query, options, progress, cancel_event):
        if mode == "author":
            return {
                "candidates": [
                    {"video_id": "7000000000000000001", "title": "候选一", "author": "测试博主", "like_count": 100, "comment_count": 10, "origin": "author_page"},
                    {"video_id": "7000000000000000002", "title": "候选二", "author": "测试博主", "like_count": 200, "comment_count": 20, "origin": "author_page"},
                ],
                "title": "博主系列 · 测试博主",
                "source": "author_public_posts",
                "warnings": ["匿名页面可能只展示部分作品"],
            }
        return {
            "candidates": [{"video_id": "7000000000000000002", "title": "领域候选", "like_count": 200, "comment_count": 20, "origin": "related_public"}],
            "title": f"领域候选 · {query}",
            "source": "domain_seed_and_related",
            "category_label": "科技AI",
            "warnings": ["当前不是全平台榜单"],
        }

    manager.discover_fn = fake_discover
    return application, manager, collected_records


def test_parse_video_and_author_inputs():
    ids = collector.parse_video_ids(
        "https://www.douyin.com/video/7561330012658928954\n"
        "分享文本 https://www.douyin.com/video/7693070488935338414\n"
        "7606847849178959119,7606847849178959119"
    )
    assert ids == ["7561330012658928954", "7693070488935338414", "7606847849178959119"]
    with pytest.raises(ValueError):
        collector.parse_video_ids("not a video")
    sec_uid = "MS4wLjABAAAAdemoAuthorOnlyForTests"
    assert collector.parse_author_sec_uid(f"https://www.douyin.com/user/{sec_uid}") == sec_uid


def test_domain_aliases():
    assert match_domain("科技AI") == "科技AI"
    assert match_domain("AI") == "科技AI"
    assert match_domain("萌宠") == "萌宠"
    assert match_domain("不存在的领域x") is None


def test_task_analysis_flags_replies(tmp_path):
    record = _record("7000000000000000001", replies=True)
    db = tmp_path / "unit-task.db"
    try:
        summary = build_task_database(
            [record],
            {"category_label": "测试任务", "include_replies": True, "reply_limit": 30},
            task_id="unit-task",
            label="单元测试",
            db_path=db,
        )
        assert summary["comments"] == 4
        assert summary["top_level_comments"] == 3
        assert summary["reply_comments"] == 1
        import sqlite3

        connection = sqlite3.connect(db)
        connection.row_factory = sqlite3.Row
        row = connection.execute("SELECT is_reply, parent_cid FROM comments WHERE cid LIKE '%-r1'").fetchone()
        assert row["is_reply"] == 1
        assert row["parent_cid"].endswith("-2")
        connection.close()
    finally:
        for suffix in ("", "-wal", "-shm"):
            sidecar = Path(str(db) + suffix)
            if sidecar.exists():
                sidecar.unlink()


def test_video_list_task_high_like_filters_and_ai(task_app):
    app, _manager, records = task_app
    records["7000000000000000001"] = _record("7000000000000000001")
    records["7000000000000000002"] = _record("7000000000000000002")
    client = app.test_client()
    response = client.post(
        "/api/tasks",
        json={
            "mode": "links",
            "input": "https://www.douyin.com/video/7000000000000000001\nhttps://www.douyin.com/video/7000000000000000002",
            "options": {"label": "测试批量", "min_likes": 20, "top_per_video": 2},
        },
    )
    assert response.status_code == 201
    task = _wait_task(client, response.get_json()["task"]["task_id"], {"completed"})
    assert task["status"] == "completed"
    task_id = task["task_id"]
    assert task["video_count"] == 2
    assert task["comment_count"] == 6
    assert "min_likes=20" in task["dashboard_url"]
    assert "top_per_video=2" in task["dashboard_url"]

    dashboard = client.get(f"/api/dashboard?task_id={task_id}").get_json()
    assert dashboard["kpis"]["videos"] == 2
    assert dashboard["kpis"]["comments"] == 3
    assert dashboard["scope"]["min_likes"] == 20
    assert dashboard["scope"]["top_per_video"] == 2

    cleared = client.get(f"/api/dashboard?task_id={task_id}&min_likes=0&top_per_video=0").get_json()
    assert cleared["kpis"]["comments"] == 6
    comments = client.get(f"/api/comments?task_id={task_id}&min_likes=20&top_per_video=2&sort=likes").get_json()
    assert comments["total"] == 3
    assert [row["like_count"] for row in comments["items"]] == [100, 80, 50]
    assert all("is_reply" in row for row in comments["items"])

    insight = client.get(f"/api/insights?task_id={task_id}")
    assert insight.status_code == 200
    data = insight.get_json()
    assert data["scope"] == "task:top2-min20"
    assert data["source"] == "rule_fallback"
    assert data["payload"]["quotes"]
    assert data["payload"]["stats"]["sample_videos"] == 2


def test_task_with_replies_and_baseline_like_filters(task_app):
    app, _manager, records = task_app
    records["7000000000000000001"] = _record("7000000000000000001", replies=True)
    client = app.test_client()
    response = client.post(
        "/api/tasks",
        json={
            "mode": "video",
            "input": "https://www.douyin.com/video/7000000000000000001",
            "options": {"include_replies": True, "reply_limit": 10},
        },
    )
    assert response.status_code == 201
    task = _wait_task(client, response.get_json()["task"]["task_id"], {"completed"})
    assert task["comment_count"] == 4
    task_id = task["task_id"]
    comments = client.get(f"/api/comments?task_id={task_id}&page_size=100").get_json()
    assert comments["total"] == 4
    replies = [item for item in comments["items"] if item["is_reply"]]
    assert len(replies) == 1 and replies[0]["parent_cid"].endswith("-2")
    dashboard = client.get(f"/api/dashboard?task_id={task_id}").get_json()
    assert dashboard["meta"]["include_replies"] == "1"

    # Baseline high-like filters also work without a task id.
    baseline = client.get("/api/dashboard?min_likes=1000").get_json()
    assert baseline["kpis"]["comments"] == 14
    baseline_comments = client.get("/api/comments?min_likes=1000&page_size=100").get_json()
    assert baseline_comments["total"] == 14
    top_one = client.get("/api/comments?top_per_video=1&page_size=100").get_json()
    assert top_one["total"] == 57
    assert all(item["is_reply"] == 0 for item in top_one["items"])


def test_candidate_flow_author_and_domain_metadata(task_app):
    app, _manager, _records = task_app
    client = app.test_client()
    response = client.post(
        "/api/tasks",
        json={"mode": "author", "input": "https://www.douyin.com/user/MS4wLjABAAAAdemoAuthorOnlyForTests"},
    )
    assert response.status_code == 201
    task_id = response.get_json()["task"]["task_id"]
    ready = _wait_task(client, task_id, {"candidate_ready", "failed"})
    assert ready["status"] == "candidate_ready", ready.get("error")
    assert [item["video_id"] for item in ready["candidates"]] == ["7000000000000000001", "7000000000000000002"]
    assert ready["progress"]["candidate_source"] == "author_public_posts"

    started = client.post(f"/api/tasks/{task_id}/start", json={"video_ids": ["7000000000000000002"]})
    assert started.status_code == 200
    done = _wait_task(client, task_id, {"completed", "failed"})
    assert done["status"] == "completed", done.get("error")
    assert done["title"] == "博主系列 · 测试博主"
    assert done["video_count"] == 1
    assert done["options"]["category_label"] == "博主系列"

    # Domain mode uses its own discovered category label.
    response = client.post("/api/tasks", json={"mode": "domain", "input": "科技AI"})
    domain_id = response.get_json()["task"]["task_id"]
    domain_ready = _wait_task(client, domain_id, {"candidate_ready", "failed"})
    assert domain_ready["status"] == "candidate_ready", domain_ready.get("error")
    assert domain_ready["options"]["category_label"] == "科技AI"
    assert domain_ready["progress"]["warnings"]


def test_invalid_task_requests(task_app):
    app, _manager, _records = task_app
    client = app.test_client()
    assert client.post("/api/tasks", json={"mode": "video", "input": "abc"}).status_code == 400
    assert client.post("/api/tasks", json={"mode": "video", "input": "7000000000000000001\n7000000000000000002"}).status_code == 400
    assert client.get("/api/tasks/no-such-task").status_code == 404


def test_domain_pool_uses_seeds_and_related_fallback(tmp_path):
    related = [
        {
            "video_id": "7999999999999999999",
            "title": "AI 工具的新用法，太强了",
            "author": "相关作者",
            "like_count": 88888,
            "comment_count": 300,
            "publish_time": "2026-01-01T00:00:00+08:00",
        }
    ]
    calls = []

    def fake_related(seed_id, *, cancel_event=None):
        calls.append(seed_id)
        return related

    result = discover_domain_candidates(
        "科技AI",
        {"candidate_limit": 20},
        baseline_db_path=DB_PATH,
        related_dir=tmp_path,
        fetch_related=fake_related,
    )
    assert result["category_label"] == "科技AI"
    assert result["source"] == "domain_seed_and_related"
    assert any(item["video_id"] == "7999999999999999999" for item in result["candidates"])
    assert result["candidates"][0]["like_count"] >= result["candidates"][-1]["like_count"]
    assert calls and len(calls) <= 3


def test_cancel_running_task(task_app):
    app, manager, _records = task_app
    started = threading.Event()

    def slow_collect(ids, options, *, progress=None, cancel_event=None):
        started.set()
        if cancel_event is not None:
            cancel_event.wait(5)
        raise collector.Cancelled("测试取消")

    manager.collect_fn = slow_collect
    client = app.test_client()
    response = client.post(
        "/api/tasks",
        json={"mode": "video", "input": "https://www.douyin.com/video/7000000000000000001"},
    )
    assert response.status_code == 201
    task_id = response.get_json()["task"]["task_id"]
    assert started.wait(3), "fake collector did not start"
    cancelled = client.post(f"/api/tasks/{task_id}/cancel")
    assert cancelled.status_code == 200
    assert cancelled.get_json()["task"]["status"] in {"cancelling", "cancelled"}
    done = _wait_task(client, task_id, {"cancelled", "failed"})
    assert done["status"] == "cancelled"


def test_task_ai_online_path(tmp_path, monkeypatch):
    record = _record("7000000000000000001")
    db = tmp_path / "online-task.db"
    build_task_database(
        [record],
        {"category_label": "测试任务", "include_replies": False},
        task_id="online-task",
        label="在线测试",
        db_path=db,
    )
    monkeypatch.setattr(task_ai, "ai_is_configured", lambda: True)
    monkeypatch.setattr(task_ai, "ai_config", lambda: {"base": "http://fake", "key": "x", "model": "fake-model"})
    payload = {
        "headline": "在线模型生成的标题",
        "summary": "在线模型生成的任务摘要。",
        "key_findings": ["发现一"],
        "sentiment_insight": "情绪说明",
        "content_insight": "内容说明",
        "recommendations": ["建议一"],
        "cautions": ["样本有限"],
        "quotes": [{"cid": "7000000000000000001-1", "reason": "高赞评论"}],
    }
    monkeypatch.setattr(task_ai, "call_llm", lambda system, user: json.dumps(payload, ensure_ascii=False))
    connection = connect(db)
    try:
        result = task_ai.generate_task_insight(
            connection,
            label="在线测试",
            min_likes=None,
            top_per_video=None,
            allow_online=True,
            force_online=True,
        )
    finally:
        connection.close()
    assert result["source"] == "llm_api"
    assert result["model"] == "fake-model"
    assert result["payload"]["headline"] == "在线模型生成的标题"
    assert result["payload"]["quotes"][0]["cid"] == "7000000000000000001-1"


def test_login_mode_options_are_bounded():
    anonymous = normalize_options({"viewer_mode": "anonymous", "max_comments": 100})
    assert anonymous["viewer_mode"] == "anonymous"
    assert anonymous["max_comments"] == 10
    authenticated = normalize_options({"viewer_mode": "authenticated"})
    assert authenticated["viewer_mode"] == "authenticated"
    assert authenticated["max_comments"] == 30
    with pytest.raises(TaskValidationError):
        normalize_options({"viewer_mode": "authenticated", "max_comments": 101})
    with pytest.raises(TaskValidationError):
        normalize_options({"viewer_mode": "authenticated", "max_comments": 0})
    with pytest.raises(TaskValidationError):
        normalize_options({"viewer_mode": "cookie"})


def test_authenticated_task_uses_local_session_and_limit(task_app):
    app, manager, _records = task_app
    auth = manager.auth_manager
    client = app.test_client()
    denied = client.post(
        "/api/tasks",
        json={
            "mode": "video",
            "input": "https://www.douyin.com/video/7000000000000000001",
            "options": {"viewer_mode": "authenticated"},
        },
    )
    assert denied.status_code == 400
    assert "登录态" in denied.get_json()["error"]

    _sign_in(auth)
    captured: dict = {}

    def collect_with_session(ids, options, *, progress=None, cancel_event=None, storage_state=None):
        captured.update(
            {
                "ids": list(ids),
                "viewer_mode": options.get("viewer_mode"),
                "max_comments": options.get("max_comments"),
                "storage_state": storage_state,
            }
        )
        return {
            "records": [_record(ids[0])],
            "errors": [],
            "requested": len(ids),
            "completed": 1,
        }

    manager.collect_fn = collect_with_session
    response = client.post(
        "/api/tasks",
        json={
            "mode": "video",
            "input": "https://www.douyin.com/video/7000000000000000001",
            "options": {"viewer_mode": "authenticated", "max_comments": 25},
        },
    )
    assert response.status_code == 201
    task = _wait_task(client, response.get_json()["task"]["task_id"], {"completed"})
    assert task["status"] == "completed"
    assert captured["viewer_mode"] == "authenticated"
    assert captured["max_comments"] == 25
    assert Path(captured["storage_state"]) == auth.state_file
    assert captured["storage_state"].endswith("storage_state.json")
    assert task["options"]["viewer_mode"] == "authenticated"
    assert task["options"]["max_comments"] == 25

    dashboard = client.get(f"/api/dashboard?task_id={task['task_id']}").get_json()
    assert dashboard["meta"]["viewer_mode"] == "authenticated"
    assert dashboard["meta"]["viewer_state"] == "authenticated_local_session"
    assert dashboard["meta"]["comment_limit"] == "25"


def test_logout_is_blocked_while_authenticated_task_is_running(task_app):
    app, manager, _records = task_app
    auth = manager.auth_manager
    _sign_in(auth)
    started = threading.Event()

    def slow_collect(ids, options, *, progress=None, cancel_event=None, storage_state=None):
        started.set()
        cancel_event.wait(5)
        raise collector.Cancelled("测试取消")

    manager.collect_fn = slow_collect
    client = app.test_client()
    response = client.post(
        "/api/tasks",
        json={
            "mode": "video",
            "input": "https://www.douyin.com/video/7000000000000000001",
            "options": {"viewer_mode": "authenticated"},
        },
    )
    assert response.status_code == 201
    task_id = response.get_json()["task"]["task_id"]
    assert started.wait(3)
    blocked = client.post("/api/auth/logout", headers=LOCAL_HEADER)
    assert blocked.status_code == 409
    assert "任务" in blocked.get_json()["error"]
    assert auth.is_ready()

    cancelled = client.post(f"/api/tasks/{task_id}/cancel")
    assert cancelled.status_code == 200
    _wait_task(client, task_id, {"cancelled"})
    cleaned = client.post("/api/auth/logout", headers=LOCAL_HEADER)
    assert cleaned.status_code == 200
    assert cleaned.get_json()["auth"]["logged_in"] is False


def test_login_wall_failure_invalidates_session_instead_of_anonymous_fallback(task_app):
    app, manager, _records = task_app
    auth = manager.auth_manager
    _sign_in(auth)

    def blocked_collect(ids, options, *, progress=None, cancel_event=None, storage_state=None):
        assert storage_state
        raise collector.LoginRequired("模拟页面仍显示未登录评论输入区")

    manager.collect_fn = blocked_collect
    client = app.test_client()
    response = client.post(
        "/api/tasks",
        json={
            "mode": "video",
            "input": "https://www.douyin.com/video/7000000000000000001",
            "options": {"viewer_mode": "authenticated"},
        },
    )
    assert response.status_code == 201
    task = _wait_task(client, response.get_json()["task"]["task_id"], {"failed"})
    assert task["status"] == "failed"
    assert "登录" in task["error"] or "登录态" in task["error"]
    status = auth.status()
    assert status["logged_in"] is False
    assert status["state"] == "invalid"
    assert not auth.state_file.exists()
    again = client.post(
        "/api/tasks",
        json={
            "mode": "video",
            "input": "https://www.douyin.com/video/7000000000000000001",
            "options": {"viewer_mode": "authenticated"},
        },
    )
    assert again.status_code == 400
