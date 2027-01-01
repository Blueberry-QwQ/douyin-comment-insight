from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest

from app import create_app
from douyin_insight import collector
from douyin_insight.auth import (
    AuthCancelled,
    AuthProfileError,
    AuthStateError,
    DouyinAuthManager,
    has_login_cookies,
    minimize_storage_state,
    storage_state_has_login,
)
from douyin_insight.config import DB_PATH


COOKIE_VALUE = "unit-test-cookie-value-not-real"
LOCAL_HEADER = {"X-DOU-PULSE-LOCAL": "1"}


def _login_state() -> dict:
    return {
        "cookies": [
            {
                "name": "sessionid",
                "value": COOKIE_VALUE,
                "domain": ".douyin.com",
                "path": "/",
                "expires": -1,
                "httpOnly": True,
                "secure": True,
                "sameSite": "Lax",
            },
            {
                "name": "sid_tt",
                "value": "unit-test-sid",
                "domain": "www.douyin.com",
                "path": "/",
                "expires": -1,
                "httpOnly": True,
                "secure": True,
                "sameSite": "Lax",
            },
            {
                "name": "analytics",
                "value": "third-party-secret-value",
                "domain": ".example.com",
                "path": "/",
            },
            {
                "name": "sessionid",
                "value": "wrong-domain-secret-value",
                "domain": ".example.com",
                "path": "/",
            },
        ],
        "origins": [
            {
                "origin": "https://www.douyin.com",
                "localStorage": [{"name": "account", "value": "unit-test-local-account"}],
            }
        ],
    }


def _make_manager(tmp_path: Path, capture_fn=None, **kwargs) -> DouyinAuthManager:
    project = tmp_path / "project"
    project.mkdir(exist_ok=True)
    return DouyinAuthManager(
        profile_dir=tmp_path / "douyin-login-profile",
        project_root=project,
        capture_fn=capture_fn or (lambda _event: _login_state()),
        **kwargs,
    )


def _wait_auth(
    manager: DouyinAuthManager,
    wanted: set[str],
    *,
    timeout: float = 5.0,
) -> dict:
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        last = manager.status()
        if last["state"] in wanted and not last["active"]:
            return last
        time.sleep(0.02)
    raise AssertionError(f"auth did not reach {wanted}; last={last}")


def test_login_cookie_detection_uses_names_not_identity():
    assert has_login_cookies(
        [{"name": "sessionid", "value": "dummy", "domain": ".douyin.com"}]
    )
    assert has_login_cookies(
        [{"name": "sid_tt", "value": "dummy", "domain": "www.douyin.com"}]
    )
    assert not has_login_cookies(
        [{"name": "sessionid", "value": "", "domain": ".douyin.com"}]
    )
    assert not has_login_cookies(
        [{"name": "sessionid", "value": "dummy", "domain": ".example.com"}]
    )
    assert not has_login_cookies(
        [{"name": "odin_tt", "value": "dummy", "domain": ".douyin.com"}]
    )
    assert not has_login_cookies([])


def test_minimize_storage_state_keeps_only_douyin_cookies():
    minimized = minimize_storage_state(_login_state())
    names = [cookie["name"] for cookie in minimized["cookies"]]
    assert names == ["sessionid", "sid_tt"]
    assert minimized["origins"] == []
    assert all(cookie["domain"].endswith("douyin.com") for cookie in minimized["cookies"])
    payload = json.dumps(minimized, ensure_ascii=False)
    assert "third-party-secret-value" not in payload
    assert "wrong-domain-secret-value" not in payload
    assert "unit-test-local-account" not in payload
    assert storage_state_has_login(minimized)


@pytest.mark.parametrize("kind", ["inside", "project_parent", "home", "root"])
def test_login_profile_must_be_outside_project_and_not_broad_directories(tmp_path, kind):
    project = tmp_path / "project"
    project.mkdir()
    if kind == "inside":
        profile = project / "login-profile"
    elif kind == "project_parent":
        profile = project.parent
    elif kind == "home":
        profile = Path.home()
    else:
        profile = Path(Path.cwd().anchor)
    manager = DouyinAuthManager(profile_dir=profile, project_root=project)
    status = manager.status()
    assert status["available"] is False
    assert status["logged_in"] is False
    assert "目录" in status["message"]
    with pytest.raises(AuthProfileError):
        manager.start_login()


def test_local_login_saves_minimal_session_without_leaking_cookie(tmp_path):
    manager = _make_manager(tmp_path)
    assert manager.status()["state"] == "not_logged_in"
    started = manager.start_login()
    assert started["state"] in {"opening", "saved"}
    status = _wait_auth(manager, {"saved"})
    assert status["logged_in"] is True
    assert status["error"] is None
    assert status["profile_dir"] == str(tmp_path / "douyin-login-profile")
    state_path = manager.session_path()
    assert state_path is not None and state_path.is_file()
    saved = json.loads(state_path.read_text(encoding="utf-8"))
    assert [cookie["name"] for cookie in saved["cookies"]] == ["sessionid", "sid_tt"]
    assert saved["origins"] == []
    assert COOKIE_VALUE not in json.dumps(status, ensure_ascii=False)
    assert "third-party-secret-value" not in state_path.read_text(encoding="utf-8")
    assert (manager.profile_dir / manager.MARKER_NAME).is_file()
    with pytest.raises(AuthStateError):
        manager.start_login()


def test_cancel_login_closes_attempt_without_saving(tmp_path):
    started = threading.Event()
    scratch = tmp_path / "douyin-login-profile" / ".browser-unit-test"

    def capture(cancel_event):
        scratch.mkdir(parents=True, exist_ok=True)
        (scratch / "Cookies").write_text("dummy", encoding="utf-8")
        started.set()
        while not cancel_event.is_set():
            time.sleep(0.01)
        raise AuthCancelled("test cancel")

    manager = _make_manager(tmp_path, capture_fn=capture)
    first = manager.start_login()
    assert first["active"] is True
    assert started.wait(3)
    # A second start while the window is open must not spawn another login.
    again = manager.start_login()
    assert again["active"] is True
    manager.cancel_login()
    status = _wait_auth(manager, {"cancelled"})
    assert status["logged_in"] is False
    assert not manager.state_file.exists()
    assert not scratch.exists()
    assert status["can_cleanup"] is True


def test_login_failure_does_not_echo_browser_exception(tmp_path):
    def capture(_cancel_event):
        raise RuntimeError(f"browser failed with {COOKIE_VALUE}")

    manager = _make_manager(tmp_path, capture_fn=capture)
    manager.start_login()
    status = _wait_auth(manager, {"failed"})
    assert status["logged_in"] is False
    assert COOKIE_VALUE not in json.dumps(status, ensure_ascii=False)
    assert status["message"] == status["error"]
    assert not manager.state_file.exists()


def test_logout_refuses_unmarked_directory_and_removes_owned_one(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    unowned = tmp_path / "foreign-profile"
    unowned.mkdir()
    keep = unowned / "keep.txt"
    keep.write_text("do not delete", encoding="utf-8")
    manager = DouyinAuthManager(profile_dir=unowned, project_root=project)
    assert manager.status()["can_cleanup"] is False
    with pytest.raises(AuthProfileError):
        manager.start_login()
    with pytest.raises(AuthProfileError):
        manager.logout()
    assert keep.read_text(encoding="utf-8") == "do not delete"

    owned = _make_manager(tmp_path)
    owned.start_login()
    _wait_auth(owned, {"saved"})
    cleaned = owned.logout()
    assert cleaned["logged_in"] is False
    assert cleaned["state"] == "not_logged_in"
    assert not owned.profile_dir.exists()


def test_session_can_be_invalidated_and_user_can_login_again(tmp_path):
    manager = _make_manager(tmp_path)
    manager.start_login()
    _wait_auth(manager, {"saved"})
    assert manager.session_path() is not None
    manager.invalidate_session("任务未通过本机登录态检查。")
    status = manager.status()
    assert status["state"] == "invalid"
    assert status["logged_in"] is False
    assert status["error"] == "任务未通过本机登录态检查。"
    assert not manager.state_file.exists()
    assert manager.profile_dir.is_dir()
    manager.start_login()
    _wait_auth(manager, {"saved"})
    assert manager.is_ready()


def test_auth_api_requires_local_header_and_works_end_to_end(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    manager = DouyinAuthManager(
        profile_dir=tmp_path / "douyin-login-profile",
        project_root=project,
        capture_fn=lambda _event: _login_state(),
    )
    application = create_app(DB_PATH, task_dir=tmp_path / "tasks", auth_manager=manager)
    application.config.update(TESTING=True)
    client = application.test_client()

    status = client.get("/api/auth/status").get_json()["auth"]
    assert status["logged_in"] is False
    denied = client.post("/api/auth/login")
    assert denied.status_code == 403
    assert manager.status()["state"] == "not_logged_in"

    started = client.post("/api/auth/login", headers=LOCAL_HEADER)
    assert started.status_code == 200
    _wait_auth(manager, {"saved"})
    saved = client.get("/api/auth/status").get_json()["auth"]
    assert saved["logged_in"] is True
    assert COOKIE_VALUE not in json.dumps(saved, ensure_ascii=False)

    remote = client.get(
        "/api/auth/status",
        environ_overrides={"REMOTE_ADDR": "192.0.2.10"},
    )
    assert remote.status_code == 403
    remote_tasks = client.get(
        "/api/tasks",
        environ_overrides={"REMOTE_ADDR": "192.0.2.10"},
    )
    assert remote_tasks.status_code == 403

    logout = client.post("/api/auth/logout", headers=LOCAL_HEADER)
    assert logout.status_code == 200
    assert logout.get_json()["auth"]["logged_in"] is False
    assert not manager.profile_dir.exists()


def test_authenticated_view_fails_closed_when_login_wall_is_visible():
    class FakeLocator:
        def __init__(self, visible: bool):
            self.visible = visible

        def count(self):
            return 1

        def nth(self, _index):
            return self

        def is_visible(self):
            return self.visible

    class FakePage:
        def __init__(self, login_wall: bool):
            self.login_wall = login_wall

        def locator(self, selector):
            return FakeLocator(self.login_wall and selector == ".comment-input-un-login-container")

    class FakeContext:
        def __init__(self, cookies):
            self._cookies = cookies

        def cookies(self, _url):
            return self._cookies

    login_cookie = [{"name": "sessionid", "value": "dummy", "domain": ".douyin.com"}]
    anonymous_cookie = [{"name": "s_v_web_id", "value": "dummy", "domain": ".douyin.com"}]
    with pytest.raises(collector.LoginRequired):
        collector._assert_authenticated_view(FakeContext(anonymous_cookie), FakePage(False))
    with pytest.raises(collector.LoginRequired):
        collector._assert_authenticated_view(FakeContext(login_cookie), FakePage(True))
    collector._assert_authenticated_view(FakeContext(login_cookie), FakePage(False))


def test_authenticated_collection_requires_existing_session_before_browser(tmp_path):
    options = {"viewer_mode": "authenticated", "max_comments": 30}
    with pytest.raises(collector.LoginRequired):
        collector.collect_videos(["7000000000000000001"], options)
    with pytest.raises(collector.LoginRequired):
        collector.collect_videos(
            ["7000000000000000001"],
            options,
            storage_state=tmp_path / "missing-session.json",
        )


def test_extract_comments_respects_viewer_limit():
    state = collector.CaptureState()
    state.top_pages = [
        {
            "request_cursor": "0",
            "payload": {
                "comments": [
                    {"cid": str(index), "text": "测试评论", "digg_count": 10}
                    for index in range(12)
                ],
                "cursor": "12",
                "has_more": 1,
                "total": 12,
            },
        }
    ]
    top, replies, _pages = collector._extract_comments(
        state,
        include_replies=False,
        reply_limit=0,
        limit=4,
    )
    assert [comment["cid"] for comment in top] == ["0", "1", "2", "3"]
    assert replies == []
