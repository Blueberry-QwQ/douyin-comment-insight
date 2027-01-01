"""Optional local, read-only Douyin login session management.

The user performs the QR login personally in a visible Edge window. The
application never asks for a password, reads account identity, or performs
interactions on the user's behalf. Only Douyin session cookies are retained,
using a private directory outside the project tree; browser scratch data and
all other origins are discarded after the login window closes.
"""

from __future__ import annotations

import json
import os
import shutil
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from .config import (
    ANONYMOUS_COMMENT_LIMIT,
    LOGGED_IN_COMMENT_LIMIT_DEFAULT,
    LOGGED_IN_COMMENT_LIMIT_MAX,
    LOGIN_ENTRY_URL,
    LOGIN_PROFILE_DIR,
    LOGIN_WAIT_SECONDS,
    ROOT,
)

LOGIN_COOKIE_NAMES = frozenset({"sessionid", "sessionid_ss", "sid_tt", "sid_guard"})
LOGIN_REQUIRED_MESSAGE = (
    "尚未保存可用的本机登录态。请先打开登录窗口，由你本人扫码登录后再使用本机登录态任务。"
)


class AuthError(RuntimeError):
    """Base error for the optional local login workflow."""


class AuthStateError(AuthError):
    """The requested login operation is not valid in the current state."""


class AuthProfileError(AuthError):
    """The dedicated login directory is unsafe or not owned by this project."""


class AuthCancelled(AuthError):
    """The user cancelled the login window."""


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _douyin_domain(domain: Any) -> bool:
    value = str(domain or "").strip().lower().lstrip(".")
    return value == "douyin.com" or value.endswith(".douyin.com")


def has_login_cookies(cookies: Any) -> bool:
    """Check only presence/name of known session cookies, never their values."""
    if not isinstance(cookies, list):
        return False
    for cookie in cookies:
        if not isinstance(cookie, dict):
            continue
        if str(cookie.get("name") or "") not in LOGIN_COOKIE_NAMES:
            continue
        domain = cookie.get("domain")
        if domain and not _douyin_domain(domain):
            continue
        if str(cookie.get("value") or "").strip():
            return True
    return False


def storage_state_has_login(state: Any) -> bool:
    return isinstance(state, dict) and has_login_cookies(state.get("cookies"))


def minimize_storage_state(state: Any) -> dict[str, Any]:
    """Keep only Douyin cookies; discard other sites and all localStorage."""
    cookies: list[dict[str, Any]] = []
    if isinstance(state, dict) and isinstance(state.get("cookies"), list):
        for cookie in state["cookies"]:
            if not isinstance(cookie, dict):
                continue
            if _douyin_domain(cookie.get("domain")):
                cookies.append(dict(cookie))
    # Deliberately omit origins/localStorage: sessions use cookies, and this
    # avoids carrying unrelated account or page state into the saved file.
    return {"cookies": cookies, "origins": []}


def load_storage_state(path: str | Path) -> dict[str, Any] | None:
    file_path = Path(path)
    try:
        if not file_path.is_file() or file_path.stat().st_size > 2_000_000:
            return None
        state = json.loads(file_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return state if storage_state_has_login(state) else None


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


def _is_within(child: Path, parent: Path) -> bool:
    try:
        child_key = os.path.normcase(str(child))
        parent_key = os.path.normcase(str(parent))
        return os.path.commonpath([child_key, parent_key]) == parent_key
    except (ValueError, OSError):
        return False


class DouyinAuthManager:
    """Manage one optional local login session and its status."""

    MARKER_NAME = ".douyin-comment-insight-profile.json"
    STATE_NAME = "storage_state.json"

    def __init__(
        self,
        *,
        profile_dir: str | Path | None = None,
        project_root: str | Path | None = None,
        entry_url: str | None = None,
        wait_seconds: int | None = None,
        capture_fn: Callable[[threading.Event], dict[str, Any]] | None = None,
    ):
        raw_profile = Path(profile_dir if profile_dir is not None else LOGIN_PROFILE_DIR)
        self.project_root = Path(project_root or ROOT).expanduser().resolve(strict=False)
        self._lock = threading.RLock()
        self._cancel_event: threading.Event | None = None
        self._thread: threading.Thread | None = None
        self._job_active = False
        self._state = "not_logged_in"
        self._message = "默认匿名访问；尚未保存本机登录态。"
        self._error: str | None = None
        self._started_at: str | None = None
        self._finished_at: str | None = None
        self.entry_url = entry_url or LOGIN_ENTRY_URL
        self.wait_seconds = int(wait_seconds or LOGIN_WAIT_SECONDS)
        self._capture_fn = capture_fn or self._capture_with_browser
        self._profile_error: str | None = None
        try:
            self.profile_dir = self._validate_profile_dir(raw_profile)
        except AuthProfileError as exc:
            self.profile_dir = raw_profile.expanduser().resolve(strict=False)
            self._profile_error = str(exc)
        self.state_file = self.profile_dir / self.STATE_NAME
        self.marker_file = self.profile_dir / self.MARKER_NAME
        with self._lock:
            if self._profile_error:
                self._state = "failed"
                self._message = self._profile_error
                self._error = self._profile_error
            elif self._session_ready_locked():
                self._state = "saved"
                self._message = "本机登录态已保存；实际可用性以任务访问结果为准。"

    # ------------------------------------------------------------------ paths
    def _validate_profile_dir(self, path: Path) -> Path:
        resolved = path.expanduser().resolve(strict=False)
        project = self.project_root
        if resolved == Path(resolved.anchor):
            raise AuthProfileError("登录专用目录不能是磁盘根目录，请更换 DOUYIN_PROFILE_DIR。")
        try:
            home = Path.home().resolve(strict=False)
            if resolved == home:
                raise AuthProfileError("登录专用目录不能是用户主目录，请更换 DOUYIN_PROFILE_DIR。")
        except OSError:
            pass
        if _is_within(resolved, project):
            raise AuthProfileError(
                "登录专用目录必须位于项目目录之外，以免被 Git、压缩包或清理脚本带入。"
            )
        for ancestor in project.parents:
            try:
                if os.path.normcase(str(resolved)) == os.path.normcase(str(ancestor)):
                    raise AuthProfileError("登录专用目录不能是项目所在父目录，请使用单独的子目录。")
            except OSError:
                continue
        return resolved

    def _require_profile_path(self) -> Path:
        if self._profile_error:
            raise AuthProfileError(self._profile_error)
        return self._validate_profile_dir(self.profile_dir)

    def _marker_valid(self) -> bool:
        try:
            marker = json.loads(self.marker_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        return (
            isinstance(marker, dict)
            and marker.get("app") == "douyin-comment-insight"
            and marker.get("purpose") == "local-login-profile"
        )

    def _ensure_profile_dir(self) -> None:
        """Create the dedicated directory only when it is absent or empty."""
        path = self._require_profile_path()
        if path.exists():
            if not path.is_dir():
                raise AuthProfileError("DOUYIN_PROFILE_DIR 指向的不是目录，无法用于本机登录。")
            if self.marker_file.exists():
                if not self._marker_valid():
                    raise AuthProfileError(
                        "登录专用目录的标记文件无效，未启动；请更换 DOUYIN_PROFILE_DIR 指向新的空目录。"
                    )
                return
            try:
                nonempty = any(path.iterdir())
            except OSError as exc:
                raise AuthProfileError("无法读取登录专用目录，未启动登录窗口。") from exc
            if nonempty:
                raise AuthProfileError(
                    "登录专用目录已存在且不是本项目创建，未启动登录窗口；"
                    "请更换 DOUYIN_PROFILE_DIR 指向新的空目录。"
                )
        else:
            try:
                path.mkdir(parents=True, exist_ok=False)
            except OSError as exc:
                raise AuthProfileError("无法创建登录专用目录，未启动登录窗口。") from exc
        marker = {
            "app": "douyin-comment-insight",
            "purpose": "local-login-profile",
            "format": 1,
            "created_at": _now(),
            "note": "本机专用登录目录；仅保存按站点筛选后的会话 Cookie。",
        }
        try:
            _atomic_write_json(self.marker_file, marker)
        except OSError as exc:
            raise AuthProfileError("无法写入登录专用目录标记，未启动登录窗口。") from exc

    # ------------------------------------------------------------------ status
    def _session_ready_locked(self) -> bool:
        if self._profile_error:
            return False
        return load_storage_state(self.state_file) is not None

    def _active_locked(self) -> bool:
        return self._job_active

    def _can_cleanup_locked(self) -> bool:
        if self._profile_error or self._active_locked():
            return False
        return self.profile_dir.is_dir() and self.marker_file.exists() and self._marker_valid()

    def status(self) -> dict[str, Any]:
        with self._lock:
            ready = self._session_ready_locked()
            if not self._active_locked():
                if ready and self._state in {"not_logged_in", "cancelled"}:
                    self._state = "saved"
                elif not ready and self._state == "saved":
                    self._state = "not_logged_in"
            saved_at = None
            if ready:
                try:
                    saved_at = datetime.fromtimestamp(self.state_file.stat().st_mtime).astimezone().isoformat(
                        timespec="seconds"
                    )
                except OSError:
                    saved_at = None
            return {
                "state": self._state,
                "logged_in": ready,
                "active": self._active_locked(),
                "message": self._message,
                "error": self._error,
                "available": self._profile_error is None,
                "profile_dir": str(self.profile_dir),
                "profile_present": self.profile_dir.is_dir(),
                "can_cleanup": self._can_cleanup_locked(),
                "saved_at": saved_at,
                "started_at": self._started_at,
                "finished_at": self._finished_at,
                "limits": {
                    "anonymous": ANONYMOUS_COMMENT_LIMIT,
                    "authenticated_default": LOGGED_IN_COMMENT_LIMIT_DEFAULT,
                    "authenticated_max": LOGGED_IN_COMMENT_LIMIT_MAX,
                },
            }

    def is_ready(self) -> bool:
        with self._lock:
            return self._session_ready_locked()

    def session_path(self) -> Path | None:
        with self._lock:
            return self.state_file if self._session_ready_locked() else None

    def invalidate_session(self, message: str) -> None:
        """Forget a session that failed an explicit login-wall check."""
        with self._lock:
            if self._active_locked():
                return
            try:
                self.state_file.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                # The task error remains authoritative; status will show no
                # usable session if the file still contains only invalid data.
                return
            self._state = "invalid"
            self._message = message
            self._error = message
            self._finished_at = _now()
            self._remove_browser_scratch()

    # ------------------------------------------------------------------ login
    def start_login(self) -> dict[str, Any]:
        with self._lock:
            if self._active_locked():
                return self.status()
            if self._profile_error:
                raise AuthProfileError(self._profile_error)
            if self._session_ready_locked():
                raise AuthStateError(
                    "本机已经保存登录态；如需更换账号，请先“退出并清理”，再重新扫码登录。"
                )
            self._ensure_profile_dir()
            self._remove_browser_scratch()
            try:
                self.state_file.unlink()
            except FileNotFoundError:
                pass
            except OSError as exc:
                raise AuthError("无法清理失效的本机登录态文件，请重试。") from exc
            self._cancel_event = threading.Event()
            self._state = "opening"
            self._message = "正在启动本机登录窗口。"
            self._error = None
            self._started_at = _now()
            self._finished_at = None
            thread = threading.Thread(
                target=self._login_worker,
                name="douyin-local-login",
                daemon=True,
            )
            self._thread = thread
            self._job_active = True
        thread.start()
        return self.status()

    def cancel_login(self) -> dict[str, Any]:
        with self._lock:
            if (
                self._active_locked()
                and self._state not in {"saved", "failed", "cancelled"}
                and self._cancel_event is not None
            ):
                self._cancel_event.set()
                if self._state != "cancelling":
                    self._state = "cancelling"
                    self._message = "正在关闭登录窗口，取消本次登录。"
            return self.status()

    def logout(self) -> dict[str, Any]:
        with self._lock:
            if self._active_locked():
                raise AuthStateError("登录窗口仍在运行，请先取消登录，再清理登录态。")
            path = self._require_profile_path()
            if not path.exists():
                self._state = "not_logged_in"
                self._message = "本机没有保存的登录态。"
                self._error = None
                self._finished_at = _now()
                return self.status()
            if not path.is_dir():
                raise AuthProfileError("登录专用路径不是目录，未执行清理。")
            if not self._marker_valid():
                raise AuthProfileError(
                    "登录专用目录缺少本项目的安全标记，未执行清理；请手动确认后再处理该目录。"
                )
            target = self._validate_profile_dir(path)
            try:
                shutil.rmtree(target)
            except OSError as exc:
                raise AuthError("清理登录专用目录失败，请关闭占用该目录的程序后重试。") from exc
            self._state = "not_logged_in"
            self._message = "已清理本机登录态和专用登录目录；默认匿名访问。"
            self._error = None
            self._finished_at = _now()
            return self.status()

    def _set_active_state(self, state: str, message: str) -> None:
        with self._lock:
            if not self._active_locked():
                return
            event = self._cancel_event
            if event is not None and event.is_set():
                raise AuthCancelled("登录已取消")
            self._state = state
            self._message = message

    def _login_worker(self) -> None:
        try:
            if self._cancel_event is not None and self._cancel_event.is_set():
                raise AuthCancelled("登录已取消")
            captured = self._capture_fn(self._cancel_event)
            minimized = minimize_storage_state(captured)
            if not storage_state_has_login(minimized):
                raise AuthError("未检测到抖音登录会话 Cookie，未保存登录态。请重试并确认已在窗口中完成登录。")
            with self._lock:
                event = self._cancel_event
                if event is not None and event.is_set():
                    raise AuthCancelled("登录已取消")
                self._state = "saving"
                self._message = "已检测到登录态，正在保存到项目外的专用目录。"
                try:
                    _atomic_write_json(self.state_file, minimized)
                except OSError as exc:
                    raise AuthError("保存本机登录态失败，请检查专用目录权限后重试。") from exc
                self._state = "saved"
                self._message = "本机登录态已保存；仅在本次本机任务中只读使用，可随时退出并清理。"
                self._error = None
                self._finished_at = _now()
        except AuthCancelled:
            with self._lock:
                self._state = "cancelled"
                self._message = "已取消登录，未保存新的登录态。可以重试或清理专用登录目录。"
                self._error = None
                self._finished_at = _now()
        except AuthError as exc:
            message = str(exc) or "本机登录失败，请重试。"
            with self._lock:
                self._state = "failed"
                self._message = message
                self._error = message
                self._finished_at = _now()
        except Exception:  # noqa: BLE001 - never echo browser exception text in the UI
            message = "启动或操作登录窗口失败。请确认本机 Edge 可用后重试，或查看选择的本机登录目录是否有权限。"
            with self._lock:
                self._state = "failed"
                self._message = message
                self._error = message
                self._finished_at = _now()
        finally:
            with self._lock:
                self._cancel_event = None
                self._thread = None
                try:
                    self._remove_browser_scratch()
                except AuthError:
                    pass
                self._job_active = False

    def _browser_scratch_parent(self) -> Path | None:
        if self._profile_error:
            return None
        return self.profile_dir

    def _remove_browser_scratch(self) -> None:
        """Remove only temporary ``.browser-*`` directories we create."""
        parent = self._browser_scratch_parent()
        if parent is None or not parent.is_dir() or not self._marker_valid():
            return
        for child in parent.iterdir():
            if not child.name.startswith(".browser-"):
                continue
            try:
                resolved = child.resolve()
            except OSError:
                continue
            if resolved.parent != parent.resolve() or child.is_symlink():
                continue
            try:
                if child.is_dir():
                    shutil.rmtree(child)
                else:
                    child.unlink()
            except OSError:
                continue

    def _capture_with_browser(self, cancel_event: threading.Event | None) -> dict[str, Any]:
        """Open a visible Edge window and wait for the user's own QR login."""
        from playwright.sync_api import sync_playwright

        scratch = self.profile_dir / f".browser-{uuid.uuid4().hex[:12]}"
        context = None
        playwright = None
        try:
            playwright = sync_playwright().start()
            context = playwright.chromium.launch_persistent_context(
                user_data_dir=str(scratch),
                channel="msedge",
                headless=False,
                locale="zh-CN",
                viewport={"width": 1280, "height": 900},
                timezone_id="Asia/Shanghai",
                args=["--no-first-run", "--disable-gpu"],
            )
            page = context.pages[0] if context.pages else context.new_page()
            page.set_default_timeout(15000)
            if cancel_event is not None and cancel_event.is_set():
                raise AuthCancelled("登录已取消")
            page.goto(self.entry_url, wait_until="domcontentloaded", timeout=60000)
            self._set_active_state(
                "waiting",
                "请在本机窗口中使用抖音 App 扫码并确认登录；检测到登录态后会自动保存并关闭窗口。"
                "若窗口出现验证码或安全提示，请由你本人手动处理，本项目不会自动绕过。",
            )
            deadline = time.time() + self.wait_seconds
            while time.time() < deadline:
                if cancel_event is not None and cancel_event.is_set():
                    raise AuthCancelled("登录已取消")
                try:
                    open_pages = [item for item in context.pages if not item.is_closed()]
                    if not open_pages:
                        raise AuthError("登录窗口已关闭，未保存新的登录态。")
                    cookies = context.cookies("https://www.douyin.com/")
                except AuthError:
                    raise
                except Exception as exc:  # noqa: BLE001 - browser was closed by the user
                    raise AuthError("登录窗口已关闭，未保存新的登录态。") from exc
                if has_login_cookies(cookies):
                    if cancel_event is not None and cancel_event.is_set():
                        raise AuthCancelled("登录已取消")
                    self._set_active_state(
                        "saving",
                        "已检测到你本人的登录会话，正在关闭登录窗口并仅保存 douyin.com 的会话 Cookie。",
                    )
                    try:
                        return context.storage_state()
                    except Exception as exc:  # noqa: BLE001
                        raise AuthError("读取登录态失败，未保存。请重试。") from exc
                time.sleep(0.6)
            raise AuthError("登录窗口在等待时间内未检测到登录态，已关闭。请重试。")
        finally:
            if context is not None:
                try:
                    context.close()
                except Exception:
                    pass
            if playwright is not None:
                try:
                    playwright.stop()
                except Exception:
                    pass
            self._remove_one_scratch(scratch)

    def _remove_one_scratch(self, path: Path) -> None:
        parent = self._browser_scratch_parent()
        if parent is None or not parent.is_dir() or not self._marker_valid():
            return
        try:
            if path.is_symlink() or path.parent.resolve() != parent.resolve():
                return
            if path.is_dir():
                shutil.rmtree(path)
            elif path.exists():
                path.unlink()
        except OSError:
            pass
