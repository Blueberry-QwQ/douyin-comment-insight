"""Bounded, read-only collection for custom tasks.

Design boundaries:
- public video detail pages only;
- anonymous by default; an optional locally saved login session is only used
  when the user explicitly selects it for a task;
- no captcha bypass and no stealth fingerprinting;
- at most about ten top-level comments per video anonymously, and a bounded
  user-selected cap with a local session;
- optional reply collection only through the page's normal expand controls.

The module intentionally returns plain dictionaries so it can be replaced by
fakes during tests without touching the task queue.
"""

from __future__ import annotations

import hashlib
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

import requests
from playwright.sync_api import Browser, Page, sync_playwright

from .auth import LOGIN_REQUIRED_MESSAGE, has_login_cookies, load_storage_state
from .config import (
    ANONYMOUS_COMMENT_LIMIT,
    AUTHENTICATED_TASK_DELAY_SECONDS,
    LOGGED_IN_COMMENT_LIMIT_DEFAULT,
    LOGGED_IN_COMMENT_LIMIT_MAX,
)

SHANGHAI = timezone(timedelta(hours=8))
USER_HASH_SALT = "douyin-comment-insight-course-2026"
ProgressCallback = Callable[[dict[str, Any]], None]


class CollectionError(RuntimeError):
    """Base exception for a collection task."""


class AccessBlocked(CollectionError):
    """The public page presented a captcha/login/risk-control boundary."""


class LoginRequired(CollectionError):
    """A local-session task could not use a valid authenticated view."""


class Cancelled(CollectionError):
    """The user cancelled the task."""


def check_cancel(cancel_event) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise Cancelled("任务已取消")


def emit(progress: ProgressCallback | None, **fields: Any) -> None:
    if progress is not None:
        progress(fields)


def now_iso() -> str:
    return datetime.now(SHANGHAI).isoformat(timespec="seconds")


def iso_time(ts: Any) -> str | None:
    if ts in (None, "", 0, "0"):
        return None
    try:
        return datetime.fromtimestamp(float(ts), tz=SHANGHAI).isoformat(timespec="seconds")
    except (TypeError, ValueError, OSError):
        return None


def user_hash(uid: Any) -> str:
    raw = str(uid or "").strip()
    if not raw:
        return ""
    return hashlib.sha256((USER_HASH_SALT + "::" + raw).encode("utf-8")).hexdigest()[:12]


def normalize_comment(comment: dict[str, Any]) -> dict[str, Any]:
    user = comment.get("user") or {}
    uid = user.get("uid") or user.get("sec_uid") or comment.get("user_id") or ""
    return {
        "cid": str(comment.get("cid") or ""),
        "text_raw": comment.get("text") or "",
        "like_count": int(comment.get("digg_count") or 0),
        "reply_count": int(comment.get("reply_comment_total") or 0),
        "ip_label": comment.get("ip_label") or "",
        "create_time": int(comment.get("create_time") or 0),
        "created_at": iso_time(comment.get("create_time")),
        "user_hash": user_hash(uid),
        "is_author_digged": bool(comment.get("is_author_digged")),
    }


def extract_video_detail(payload: dict[str, Any]) -> dict[str, Any]:
    detail = payload.get("aweme_detail") or {}
    stats = detail.get("statistics") or {}
    video = detail.get("video") or {}
    cover = ((video.get("cover") or {}).get("url_list") or [None])[0]
    if not cover:
        cover = ((video.get("origin_cover") or {}).get("url_list") or [None])[0]
    hashtags: list[str] = []
    for item in detail.get("text_extra") or []:
        name = item.get("hashtag_name")
        if name and name not in hashtags:
            hashtags.append(name)
    author = detail.get("author") or {}
    return {
        "video_id": str(detail.get("aweme_id") or ""),
        "title": detail.get("desc") or "",
        "author": author.get("nickname") or "",
        "author_follower_count": int(author.get("follower_count") or 0),
        "publish_time": iso_time(detail.get("create_time")),
        "duration_ms": int(video.get("duration") or 0),
        "hashtags": hashtags,
        "cover_url": cover,
        "like_count": int(stats.get("digg_count") or 0),
        "comment_count": int(stats.get("comment_count") or 0),
        "share_count": int(stats.get("share_count") or 0),
        "collect_count": int(stats.get("collect_count") or 0),
    }


def _safe_error(exc: Exception) -> str:
    """Keep an error useful without dumping signed URLs or huge page data."""
    text = str(exc).strip() or type(exc).__name__
    text = re.sub(r"https?://\S+", "[url]", text)
    return text[:280]


def _extract_short_url(text: str) -> str | None:
    found = re.search(r"https?://[^\s]+", text)
    return found.group(0).rstrip("，。；,;）)") if found else None


def _resolve_short_url(text: str) -> str:
    url = _extract_short_url(text)
    if not url:
        raise ValueError("未找到抖音链接")
    try:
        response = requests.get(
            url,
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
            allow_redirects=True,
            timeout=20,
        )
    except requests.RequestException as exc:
        raise ValueError(f"短链接解析失败：{type(exc).__name__}") from exc
    final = str(response.url or "")
    if final and final != url:
        return final
    location = response.headers.get("location") or ""
    return location or final or url


def parse_video_ids(text: str) -> list[str]:
    """Parse video IDs from URLs, share text, or a newline separated list."""
    if not isinstance(text, str) or not text.strip():
        raise ValueError("请粘贴视频链接或视频 ID")
    ids: list[str] = []
    for raw_line in text.replace(",", "\n").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        matches = re.findall(r"(?<!\d)\d{15,22}(?!\d)", line)
        if not matches and ("http://" in line or "https://" in line):
            try:
                resolved = _resolve_short_url(line)
            except ValueError:
                resolved = ""
            matches = re.findall(r"(?<!\d)\d{15,22}(?!\d)", resolved)
        if not matches:
            raise ValueError(f"无法从这一行识别视频 ID：{line[:80]}")
        for value in matches:
            if value not in ids:
                ids.append(value)
    if not ids:
        raise ValueError("没有找到有效的视频链接或视频 ID")
    return ids


def parse_author_sec_uid(text: str) -> str:
    if not isinstance(text, str) or not text.strip():
        raise ValueError("请粘贴博主主页链接")
    raw = text.strip()
    match = re.search(r"/user/([A-Za-z0-9_\-]+)", raw)
    if match:
        return match.group(1)
    if re.fullmatch(r"MS4wLjABAAAA[A-Za-z0-9_\-]+", raw):
        return raw
    if "douyin.com" in raw:
        resolved = _resolve_short_url(raw)
        match = re.search(r"/user/([A-Za-z0-9_\-]+)", resolved)
        if match:
            return match.group(1)
    raise ValueError("无法识别博主主页链接，请使用 www.douyin.com/user/… 形式")


def _dismiss_login_modal(page: Page) -> None:
    """Dismiss the public login marketing modal; never perform a login."""
    marker = "登录后免费畅享高清视频"
    if not page.get_by_text(marker).count():
        return
    for selector in ("#douyin_login_comp_flat_panel_header .qKr0RhiL", "#login-panel-new .YoNA2Hyj"):
        locator = page.locator(selector)
        if locator.count():
            try:
                locator.first.click(timeout=2500)
                page.wait_for_timeout(600)
                if not page.get_by_text(marker).count():
                    return
            except Exception:
                pass
    try:
        box = page.get_by_text(marker).first.bounding_box()
        if box:
            page.mouse.click(box["x"] + box["width"] + 150, box["y"] - 37)
            page.wait_for_timeout(800)
    except Exception:
        pass


def _scroll_comment_panel(page: Page) -> bool:
    selector = ".parent-route-container.route-scroll-container"
    locator = page.locator(selector)
    if not locator.count():
        return False
    return bool(
        locator.first.evaluate(
            """(el) => {
                const before = el.scrollTop;
                el.scrollTop = Math.max(0, el.scrollHeight - el.clientHeight - 2);
                el.dispatchEvent(new Event('scroll', {bubbles:true}));
                return el.scrollTop !== before;
            }"""
        )
    )


def _check_captcha(page: Page) -> None:
    try:
        title = page.title()
    except Exception:
        title = ""
    if "验证码" in title:
        raise AccessBlocked(f"公开页面出现验证码中间页：{title[:80]}")


def _has_visible_selector(page: Page, selector: str) -> bool:
    try:
        locator = page.locator(selector)
        count = min(int(locator.count()), 8)
    except Exception:
        return False
    for index in range(count):
        try:
            if locator.nth(index).is_visible():
                return True
        except Exception:
            continue
    return False


def _assert_authenticated_view(context, page: Page) -> None:
    """Fail closed if a selected local session is not actually logged in."""
    try:
        cookies = context.cookies("https://www.douyin.com/")
    except Exception as exc:  # noqa: BLE001
        raise LoginRequired(
            "无法读取本机登录态或页面已关闭，任务已停止；请重新扫码登录。"
        ) from exc
    if not has_login_cookies(cookies):
        raise LoginRequired(
            "页面未识别到本机登录态，可能已经失效；任务已停止，"
            "请回到采集页退出并清理，再重新扫码登录。"
        )
    if _has_visible_selector(page, ".comment-input-un-login-container"):
        raise LoginRequired(
            "页面仍显示未登录评论输入区，本机登录态可能已失效；任务已停止，"
            "请重新扫码登录。"
        )


def _page_meta(item: dict[str, Any], index: int) -> dict[str, Any]:
    payload = item.get("payload") or {}
    return {
        "page_index": index,
        "request_cursor": item.get("request_cursor"),
        "request_count": item.get("request_count"),
        "response_cursor": payload.get("cursor"),
        "response_count": len(payload.get("comments") or []),
        "has_more": int(payload.get("has_more") or 0),
        "total": int(payload.get("total") or 0),
        "status_code": payload.get("status_code"),
    }


@dataclass
class CaptureState:
    detail: dict[str, Any] | None = None
    related: dict[str, Any] | None = None
    top_pages: list[dict[str, Any]] = field(default_factory=list)
    reply_pages: list[dict[str, Any]] = field(default_factory=list)
    reply_parse_errors: int = 0


def _make_response_handler(state: CaptureState):
    def handler(response) -> None:
        url = response.url
        try:
            if "/aweme/detail/" in url and state.detail is None:
                state.detail = response.json()
            elif "/aweme/related/" in url and state.related is None:
                state.related = response.json()
            elif "/comment/list/reply/" in url:
                try:
                    payload = response.json()
                except Exception:
                    state.reply_parse_errors += 1
                    return
                query = parse_qs(urlparse(url).query)
                state.reply_pages.append(
                    {
                        "request_comment_id": (query.get("comment_id") or query.get("reply_id") or [None])[0],
                        "payload": payload,
                    }
                )
            elif "/comment/list/" in url:
                payload = response.json()
                query = parse_qs(urlparse(url).query)
                state.top_pages.append(
                    {
                        "request_cursor": (query.get("cursor") or [None])[0],
                        "request_count": (query.get("count") or [None])[0],
                        "payload": payload,
                    }
                )
        except Exception:
            return

    return handler


def _click_reply_toggles(page: Page, state: CaptureState, cancel_event, limit: int) -> None:
    pattern = re.compile(r"展开\s*\d+\s*条回复|查看\s*\d+\s*条回复|展开更多回复")
    # The controls are rendered after the comment list responses. Give Vue
    # one paint cycle before looking for them.
    page.wait_for_timeout(1500)
    for _ in range(max(0, min(int(limit), 12))):
        check_cancel(cancel_event)
        try:
            toggles = page.get_by_text(pattern)
            if not toggles.count():
                break
            target = toggles.first
            before = len(state.reply_pages)
            target.scroll_into_view_if_needed()
            target.evaluate("el => el.click()")
        except Exception:
            break
        deadline = time.time() + 2.0
        while time.time() < deadline:
            if len(state.reply_pages) > before:
                break
            page.wait_for_timeout(250)
        page.wait_for_timeout(300)


def _dedupe_pages(pages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    unique: dict[tuple[str | None, str | None], dict[str, Any]] = {}
    for item in pages:
        payload = item.get("payload") or {}
        key = (item.get("request_cursor"), str(payload.get("cursor")))
        if key not in unique:
            unique[key] = item
    return sorted(unique.values(), key=lambda it: int(it.get("request_cursor") or 0))


def _extract_comments(
    state: CaptureState,
    *,
    include_replies: bool,
    reply_limit: int,
    limit: int = ANONYMOUS_COMMENT_LIMIT,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    pages = _dedupe_pages(state.top_pages)
    top_comments: list[dict[str, Any]] = []
    replies: list[dict[str, Any]] = []
    seen: set[str] = set()
    preview_candidates: list[tuple[str, dict[str, Any]]] = []

    for page_item in pages:
        for raw_comment in (page_item.get("payload") or {}).get("comments") or []:
            comment = normalize_comment(raw_comment)
            if comment["cid"] and comment["cid"] not in seen:
                seen.add(comment["cid"])
                top_comments.append(comment)
            if include_replies:
                preview = raw_comment.get("reply_comment") or []
                if isinstance(preview, dict):
                    preview = [preview]
                if isinstance(preview, list):
                    for raw_reply in preview:
                        if isinstance(raw_reply, dict):
                            preview_candidates.append((comment["cid"], raw_reply))
    top_comments = top_comments[: max(1, int(limit))]
    seen = {c["cid"] for c in top_comments if c.get("cid")}

    if include_replies:
        for parent_cid, raw_reply in preview_candidates:
            reply = normalize_comment(raw_reply)
            if not reply["cid"] or reply["cid"] in seen:
                continue
            reply["parent_cid"] = parent_cid
            seen.add(reply["cid"])
            replies.append(reply)
            if len(replies) >= reply_limit:
                break
        for page_item in state.reply_pages:
            if len(replies) >= reply_limit:
                break
            parent_cid = str(page_item.get("request_comment_id") or "")
            for raw_reply in (page_item.get("payload") or {}).get("comments") or []:
                reply = normalize_comment(raw_reply)
                if not reply["cid"] or reply["cid"] in seen:
                    continue
                reply["parent_cid"] = parent_cid
                seen.add(reply["cid"])
                replies.append(reply)
                if len(replies) >= reply_limit:
                    break
    return top_comments, replies[:reply_limit], pages


def _unique_top_count(state: CaptureState) -> int:
    seen: set[str] = set()
    for page_item in state.top_pages:
        for raw_comment in (page_item.get("payload") or {}).get("comments") or []:
            cid = str(raw_comment.get("cid") or "")
            if cid:
                seen.add(cid)
    return len(seen)


def _collect_one(
    browser: Browser,
    video_id: str,
    *,
    include_replies: bool,
    reply_limit: int,
    viewer_mode: str = "anonymous",
    storage_state: str | None = None,
    comment_limit: int = ANONYMOUS_COMMENT_LIMIT,
    cancel_event,
) -> dict[str, Any]:
    url = f"https://www.douyin.com/video/{video_id}"
    state = CaptureState()
    context_options: dict[str, Any] = {
        "locale": "zh-CN",
        "viewport": {"width": 1440, "height": 1000},
        "timezone_id": "Asia/Shanghai",
    }
    if viewer_mode == "authenticated":
        if not storage_state:
            raise LoginRequired(LOGIN_REQUIRED_MESSAGE)
        context_options["storage_state"] = str(storage_state)
    context = browser.new_context(**context_options)
    page = context.new_page()
    page.set_default_timeout(15000)
    page.route(
        "**/*",
        lambda route: route.abort()
        if route.request.resource_type in {"image", "media", "font"}
        else route.continue_(),
    )
    page.on("response", _make_response_handler(state))
    try:
        check_cancel(cancel_event)
        page.goto(url, wait_until="domcontentloaded", timeout=60000)
        if viewer_mode == "authenticated":
            _assert_authenticated_view(context, page)
        deadline = time.time() + 32
        while time.time() < deadline:
            check_cancel(cancel_event)
            if state.detail is not None and state.top_pages:
                break
            page.wait_for_timeout(500)
        _check_captcha(page)
        if viewer_mode == "authenticated":
            _assert_authenticated_view(context, page)
        _dismiss_login_modal(page)
        if viewer_mode == "authenticated":
            _assert_authenticated_view(context, page)

        if viewer_mode == "authenticated":
            max_scroll_rounds = min(16, max(5, (comment_limit + 9) // 10 + 2))
            max_pages = min(12, max(2, (comment_limit + 9) // 10))
        else:
            max_scroll_rounds, max_pages = 5, 2
        for _ in range(max_scroll_rounds):
            check_cancel(cancel_event)
            if _unique_top_count(state) >= comment_limit:
                break
            if len(state.top_pages) >= max_pages:
                break
            if state.top_pages:
                last = state.top_pages[-1].get("payload") or {}
                if not int(last.get("has_more") or 0):
                    break
            moved = _scroll_comment_panel(page)
            page.wait_for_timeout(1600 if viewer_mode == "anonymous" else 1800)
            if not moved and len(state.top_pages) < max_pages:
                continue

        top_comments, replies, pages = _extract_comments(
            state,
            include_replies=False,
            reply_limit=0,
            limit=comment_limit,
        )
        reply_clicks = 0
        if include_replies and top_comments:
            before_replies = len(state.reply_pages)
            _click_reply_toggles(page, state, cancel_event, reply_limit)
            reply_clicks = max(0, len(state.reply_pages) - before_replies)
            top_comments, replies, pages = _extract_comments(
                state,
                include_replies=True,
                reply_limit=reply_limit,
                limit=comment_limit,
            )

        detail = extract_video_detail(state.detail or {}) if state.detail else {}
        first_payload = (pages[0].get("payload") if pages else {}) or {}
        if not state.detail and not pages:
            raise CollectionError("页面没有返回视频信息或评论，可能是视频不可访问/链接失效")
        authenticated = viewer_mode == "authenticated"
        record: dict[str, Any] = {
            "video_id": video_id,
            "url": url,
            "title": detail.get("title") or "",
            "author": detail.get("author") or "",
            "author_follower_count": detail.get("author_follower_count") or 0,
            "publish_time": detail.get("publish_time"),
            "duration_ms": detail.get("duration_ms") or 0,
            "hashtags": detail.get("hashtags") or [],
            "cover_url": detail.get("cover_url"),
            "like_count": detail.get("like_count") or 0,
            "comment_count": detail.get("comment_count") or int(first_payload.get("total") or 0),
            "share_count": detail.get("share_count") or 0,
            "collect_count": detail.get("collect_count") or 0,
            "collected_at": now_iso(),
            "collection": {
                "source": "douyin_public_video_page",
                "viewer_state": (
                    "authenticated_local_session"
                    if authenticated
                    else "anonymous_not_logged_in"
                ),
                "viewer_mode": "authenticated" if authenticated else "anonymous",
                "comment_limit": int(comment_limit),
                "collected_top_level": len(top_comments),
                "pages_observed": len(pages),
                "page_meta": [_page_meta(item, i) for i, item in enumerate(pages)],
                "api_endpoint": "/aweme/v1/web/comment/list/",
                "viewer": "authenticated_local_session" if authenticated else "anonymous",
                "include_replies": bool(include_replies),
                "reply_limit": int(reply_limit),
                "reply_pages_observed": len(state.reply_pages),
                "reply_clicks": reply_clicks,
                "reply_parse_errors": state.reply_parse_errors,
                "stop_reason": (
                    "authenticated_target_limit_or_has_more_false"
                    if authenticated
                    else "anonymous_view_limit_or_has_more_false"
                ),
                "note": (
                    "仅以本机保存的登录态只读采集公开可见评论；不执行互动操作，"
                    "不保存昵称、头像或登录信息。"
                    if authenticated
                    else "仅采集公开可见评论；用户ID做哈希，不保存昵称、头像和登录信息。"
                ),
            },
            "comments": top_comments,
            "replies": replies,
        }
        if not state.detail:
            record["metadata_incomplete"] = True
            record["title"] = record["title"] or page.title()
        if not pages:
            record["comments_missing"] = True
        return record
    finally:
        context.close()


def collect_videos(
    video_ids: list[str],
    options: dict[str, Any],
    *,
    progress: ProgressCallback | None = None,
    cancel_event=None,
    sleep_seconds: float = 2.0,
    storage_state: str | Path | None = None,
) -> dict[str, Any]:
    include_replies = bool(options.get("include_replies"))
    reply_limit = max(1, min(200, int(options.get("reply_limit") or 30)))
    viewer_mode = str(options.get("viewer_mode") or "anonymous").strip().lower()
    if viewer_mode not in {"anonymous", "authenticated"}:
        raise CollectionError("不支持的访问方式；请使用匿名或本机登录态")
    authenticated = viewer_mode == "authenticated"
    session_file: str | None = None
    if authenticated:
        if not storage_state:
            raise LoginRequired(LOGIN_REQUIRED_MESSAGE)
        session_path = Path(storage_state)
        if load_storage_state(session_path) is None:
            raise LoginRequired(
                "本机登录态文件不存在或没有可用的会话 Cookie，请重新扫码登录。"
            )
        try:
            comment_limit = int(options.get("max_comments") or LOGGED_IN_COMMENT_LIMIT_DEFAULT)
        except (TypeError, ValueError) as exc:
            raise CollectionError("本机登录态任务的一级评论上限无效") from exc
        comment_limit = min(LOGGED_IN_COMMENT_LIMIT_MAX, max(1, comment_limit))
        session_file = str(session_path)
    else:
        comment_limit = ANONYMOUS_COMMENT_LIMIT
    records: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    total = len(video_ids)
    access_label = "本机登录态（只读）" if authenticated else "匿名公开视图"
    emit(
        progress,
        stage="正在采集视频评论",
        message=f"准备以{access_label}采集 {total} 个视频",
        current=0,
        total=total,
        comments_collected=0,
    )
    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            channel="msedge",
            headless=True,
            args=["--no-first-run", "--disable-gpu"],
        )
        try:
            for index, video_id in enumerate(video_ids, start=1):
                check_cancel(cancel_event)
                emit(
                    progress,
                    stage="正在采集视频评论",
                    message=f"正在采集第 {index}/{total} 个视频",
                    current=index - 1,
                    total=total,
                    comments_collected=sum(len(r.get("comments", [])) + len(r.get("replies", [])) for r in records),
                )
                try:
                    record = _collect_one(
                        browser,
                        video_id,
                        include_replies=include_replies,
                        reply_limit=reply_limit,
                        viewer_mode=viewer_mode,
                        storage_state=session_file,
                        comment_limit=comment_limit,
                        cancel_event=cancel_event,
                    )
                    records.append(record)
                except Cancelled:
                    raise
                except (AccessBlocked, LoginRequired):
                    # Captcha/risk-control or an invalid local session must
                    # stop collection instead of retrying or silently falling
                    # back to the anonymous view.
                    raise
                except Exception as exc:  # noqa: BLE001 - one bad video must not kill the task
                    errors.append({"video_id": video_id, "error": _safe_error(exc)})
                emit(
                    progress,
                    stage="正在采集视频评论",
                    message=f"已完成 {len(records)}/{total} 个视频" + (f"，失败 {len(errors)} 个" if errors else ""),
                    current=index,
                    total=total,
                    videos_done=len(records),
                    videos_failed=len(errors),
                    errors=errors[-8:],
                    comments_collected=sum(len(r.get("comments", [])) + len(r.get("replies", [])) for r in records),
                )
                pause = max(AUTHENTICATED_TASK_DELAY_SECONDS, sleep_seconds) if authenticated else sleep_seconds
                if pause and index < total:
                    time.sleep(max(0.0, pause))
        finally:
            browser.close()
    return {"records": records, "errors": errors, "requested": total, "completed": len(records)}


def _candidate_from_aweme(item: dict[str, Any], *, origin: str) -> dict[str, Any] | None:
    video_id = str(item.get("aweme_id") or "").strip()
    if not video_id:
        return None
    stats = item.get("statistics") or {}
    author = item.get("author") or {}
    video = item.get("video") or {}
    cover = ((video.get("cover") or {}).get("url_list") or [None])[0]
    if not cover:
        cover = ((video.get("origin_cover") or {}).get("url_list") or [None])[0]
    hashtags: list[str] = []
    for tag in item.get("text_extra") or []:
        name = tag.get("hashtag_name")
        if name and name not in hashtags:
            hashtags.append(name)
    return {
        "video_id": video_id,
        "url": f"https://www.douyin.com/video/{video_id}",
        "title": item.get("desc") or "",
        "author": author.get("nickname") or "",
        "author_follower_count": int(author.get("follower_count") or 0),
        "publish_time": iso_time(item.get("create_time")),
        "duration_ms": int(video.get("duration") or 0),
        "hashtags": hashtags,
        "cover_url": cover,
        "like_count": int(stats.get("digg_count") or 0),
        "comment_count": int(stats.get("comment_count") or 0),
        "share_count": int(stats.get("share_count") or 0),
        "collect_count": int(stats.get("collect_count") or 0),
        "origin": origin,
    }


def discover_author_candidates(
    profile_url: str,
    options: dict[str, Any],
    *,
    progress: ProgressCallback | None = None,
    cancel_event=None,
) -> dict[str, Any]:
    sec_uid = parse_author_sec_uid(profile_url)
    limit = max(1, min(60, int(options.get("candidate_limit") or 30)))
    sort_by = "latest" if options.get("author_sort") == "latest" else "likes"
    emit(progress, stage="正在读取博主公开作品", message="打开公开主页并读取作品列表", current=0, total=limit)
    raw_items: list[dict[str, Any]] = []
    seen: set[str] = set()
    profile_name = ""
    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            channel="msedge",
            headless=True,
            args=["--no-first-run", "--disable-gpu"],
        )
        context = browser.new_context(
            locale="zh-CN",
            viewport={"width": 1440, "height": 1000},
            timezone_id="Asia/Shanghai",
        )
        page = context.new_page()
        page.set_default_timeout(15000)
        page.route(
            "**/*",
            lambda route: route.abort()
            if route.request.resource_type in {"image", "media", "font"}
            else route.continue_(),
        )

        def handle_post(response) -> None:
            if "/aweme/post/" not in response.url:
                return
            try:
                payload = response.json() or {}
            except Exception:
                return
            for item in payload.get("aweme_list") or []:
                video_id = str(item.get("aweme_id") or "")
                if video_id and video_id not in seen:
                    seen.add(video_id)
                    raw_items.append(item)
        page.on("response", handle_post)
        try:
            check_cancel(cancel_event)
            page.goto(f"https://www.douyin.com/user/{sec_uid}", wait_until="domcontentloaded", timeout=60000)
            deadline = time.time() + 28
            while time.time() < deadline:
                check_cancel(cancel_event)
                if raw_items:
                    break
                page.wait_for_timeout(500)
            _check_captcha(page)
            if not raw_items:
                raise CollectionError("没有读取到该博主的公开作品，可能主页不可访问、作品为空或页面改版")
            # Public author pages may only expose the first batch anonymously.
            try:
                title_text = page.title().split(" - ")[0]
                profile_name = re.sub(r"的抖音$", "", title_text).strip()
            except Exception:
                profile_name = ""
            candidates = [
                candidate
                for item in raw_items
                if (candidate := _candidate_from_aweme(item, origin="author_page"))
            ]
            if sort_by == "latest":
                candidates.sort(key=lambda c: (str(c.get("publish_time") or ""), int(c.get("like_count") or 0)), reverse=True)
            else:
                candidates.sort(key=lambda c: (int(c.get("like_count") or 0), str(c.get("publish_time") or ""), c["video_id"]), reverse=True)
            candidates = candidates[:limit]
            emit(progress, stage="候选视频已找到", message=f"获取到 {len(candidates)} 个候选视频", current=len(candidates), total=len(candidates))
            return {
                "candidates": candidates,
                "title": f"博主系列 · {profile_name}" if profile_name else f"博主系列 · {sec_uid[:12]}",
                "source": "author_public_posts",
                "warnings": [
                    f"匿名主页当前读取到 {len(raw_items)} 个公开作品；页面是否可继续加载更多由平台决定。"
                ],
            }
        finally:
            context.close()
            browser.close()


def fetch_related_items(
    seed_video_id: str,
    *,
    cancel_event=None,
    timeout: float = 12.0,
) -> list[dict[str, Any]]:
    """Fetch public related recommendations for a seed video (used as fallback)."""
    items: list[dict[str, Any]] = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="msedge", headless=True, args=["--no-first-run", "--disable-gpu"])
        context = browser.new_context(locale="zh-CN", viewport={"width": 1440, "height": 1000}, timezone_id="Asia/Shanghai")
        page = context.new_page()
        page.set_default_timeout(15000)
        page.route("**/*", lambda route: route.abort() if route.request.resource_type in {"image", "media", "font"} else route.continue_())
        holder: dict[str, Any] = {}

        def handle(response) -> None:
            if "/aweme/related/" in response.url and "payload" not in holder:
                try:
                    holder["payload"] = response.json() or {}
                except Exception:
                    pass

        page.on("response", handle)
        try:
            check_cancel(cancel_event)
            page.goto(f"https://www.douyin.com/video/{seed_video_id}", wait_until="domcontentloaded", timeout=60000)
            deadline = time.time() + timeout
            while time.time() < deadline:
                check_cancel(cancel_event)
                if "payload" in holder:
                    break
                page.wait_for_timeout(500)
            _check_captcha(page)
            for item in (holder.get("payload") or {}).get("aweme_list") or []:
                candidate = _candidate_from_aweme(item, origin="related")
                if candidate:
                    items.append(candidate)
        except Cancelled:
            raise
        except Exception:
            pass
        finally:
            context.close()
            browser.close()
    return items
