#!/usr/bin/env python
"""采集抖音公开视频页的公开评论（匿名视图）。

设计原则：
1. 只访问公开视频详情页，不登录、不绕过验证码、不使用账号池；
2. 匿名页面最多公开显示 10 条一级评论，本脚本遵守该限制；
3. 记录分页游标与 API 响应元数据，作为“翻页采集”的可核查证据；
4. 对评论用户 ID 做哈希后再落盘，不保存昵称、头像等身份信息。

运行示例：
    python scripts/crawl_douyin.py --ids 7561330012658928954 7606847849178959119
    python scripts/crawl_douyin.py --ids-file data/seeds.txt --discover-related
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from playwright.sync_api import Browser, Page, TimeoutError as PlaywrightTimeoutError, sync_playwright

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_IDS_FILE = ROOT / "data" / "seeds.txt"
RAW_VIDEO_DIR = ROOT / "data" / "raw" / "videos"
RELATED_DIR = ROOT / "data" / "raw" / "related"
ERROR_LOG = ROOT / "data" / "raw" / "errors.jsonl"
SHANGHAI = timezone(timedelta(hours=8))
USER_HASH_SALT = "douyin-comment-insight-course-2026"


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


@dataclass
class CaptureState:
    detail: dict[str, Any] | None = None
    related: dict[str, Any] | None = None
    comment_pages: list[dict[str, Any]] = field(default_factory=list)


def _response_handler(state: CaptureState):
    def handler(response):
        url = response.url
        try:
            if "/aweme/detail/" in url and state.detail is None:
                state.detail = response.json()
            elif "/aweme/related/" in url and state.related is None:
                state.related = response.json()
            elif "/comment/list/" in url:
                payload = response.json()
                query = parse_qs(urlparse(url).query)
                state.comment_pages.append(
                    {
                        "request_url": url,
                        "request_cursor": (query.get("cursor") or [None])[0],
                        "request_count": (query.get("count") or [None])[0],
                        "payload": payload,
                    }
                )
        except Exception:
            # A response can be aborted or may not be valid JSON; it is safe to ignore.
            return

    return handler


def dismiss_login_modal(page: Page) -> None:
    """关闭“登录后免费畅享高清视频”的营销弹窗；不进行任何登录。"""
    marker = "登录后免费畅享高清视频"
    if not page.get_by_text(marker).count():
        return
    selectors = [
        "#douyin_login_comp_flat_panel_header .qKr0RhiL",
        "#login-panel-new .YoNA2Hyj",
    ]
    for selector in selectors:
        locator = page.locator(selector)
        if locator.count():
            try:
                locator.first.click(timeout=2500)
                page.wait_for_timeout(600)
                if not page.get_by_text(marker).count():
                    return
            except Exception:
                pass
    # The modal is centered in a fixed 1440x1000 viewport; click its top-right X.
    try:
        box = page.get_by_text(marker).first.bounding_box()
        if box:
            page.mouse.click(box["x"] + box["width"] + 150, box["y"] - 37)
            page.wait_for_timeout(800)
    except Exception:
        pass


def scroll_comment_panel(page: Page) -> bool:
    selector = ".parent-route-container.route-scroll-container"
    locator = page.locator(selector)
    if not locator.count():
        return False
    return bool(
        locator.first.evaluate(
            """(el) => {
                const before = el.scrollTop;
                el.scrollTop = Math.max(0, el.scrollHeight - el.clientHeight - 2);
                el.dispatchEvent(new Event('scroll', {bubbles: true}));
                return el.scrollTop !== before;
            }"""
        )
    )


def page_meta_for_capture(item: dict[str, Any], index: int) -> dict[str, Any]:
    payload = item.get("payload") or {}
    comments = payload.get("comments") or []
    return {
        "page_index": index,
        "request_cursor": item.get("request_cursor"),
        "request_count": item.get("request_count"),
        "response_cursor": payload.get("cursor"),
        "response_count": len(comments),
        "has_more": int(payload.get("has_more") or 0),
        "total": int(payload.get("total") or 0),
        "status_code": payload.get("status_code"),
    }


def public_related_items(payload: dict[str, Any], seed_id: str) -> list[dict[str, Any]]:
    items = []
    for item in payload.get("aweme_list") or []:
        stats = item.get("statistics") or {}
        author = item.get("author") or {}
        items.append(
            {
                "seed_id": seed_id,
                "video_id": str(item.get("aweme_id") or ""),
                "title": item.get("desc") or "",
                "author": author.get("nickname") or "",
                "like_count": int(stats.get("digg_count") or 0),
                "comment_count": int(stats.get("comment_count") or 0),
                "share_count": int(stats.get("share_count") or 0),
                "publish_time": iso_time(item.get("create_time")),
            }
        )
    return items


def collect_one(
    browser: Browser,
    video_id: str,
    *,
    discover_related: bool,
    allow_media: bool,
    screenshot_dir: Path | None,
    sleep_seconds: float,
) -> dict[str, Any] | None:
    url = f"https://www.douyin.com/video/{video_id}"
    state = CaptureState()
    context = browser.new_context(
        locale="zh-CN",
        viewport={"width": 1440, "height": 1000},
        timezone_id="Asia/Shanghai",
    )
    page = context.new_page()
    page.set_default_timeout(15000)
    if not allow_media:
        page.route(
            "**/*",
            lambda route: route.abort()
            if route.request.resource_type in {"image", "media", "font"}
            else route.continue_(),
        )
    page.on("response", _response_handler(state))

    try:
        page.goto(url, wait_until="domcontentloaded", timeout=60000)
        deadline = time.time() + 35
        while time.time() < deadline:
            if state.detail is not None and state.comment_pages:
                break
            page.wait_for_timeout(500)

        title = page.title()
        if "验证码中间页" in title or "验证码" in title:
            raise RuntimeError(f"anonymous viewer hit captcha: {title}")

        dismiss_login_modal(page)
        if screenshot_dir:
            screenshot_dir.mkdir(parents=True, exist_ok=True)
            try:
                page.screenshot(path=str(screenshot_dir / f"{video_id}_page0.png"))
            except Exception:
                pass

        # Load at most the second page. Page 2 normally ends with a login prompt.
        for attempt in range(5):
            if len(state.comment_pages) >= 2:
                break
            if state.comment_pages:
                last = state.comment_pages[-1].get("payload") or {}
                if not int(last.get("has_more") or 0):
                    break
            moved = scroll_comment_panel(page)
            page.wait_for_timeout(1800)
            if not moved and len(state.comment_pages) < 2:
                continue

        if screenshot_dir:
            try:
                page.screenshot(path=str(screenshot_dir / f"{video_id}_page1.png"))
            except Exception:
                pass

        # De-duplicate pages by (request cursor, response cursor) and comments by cid.
        unique_pages: dict[tuple[str | None, str | None], dict[str, Any]] = {}
        for item in state.comment_pages:
            payload = item.get("payload") or {}
            key = (item.get("request_cursor"), str(payload.get("cursor")))
            if key not in unique_pages:
                unique_pages[key] = item
        ordered_pages = sorted(
            unique_pages.values(),
            key=lambda it: int(it.get("request_cursor") or 0),
        )
        comments: list[dict[str, Any]] = []
        seen_cids: set[str] = set()
        for page_item in ordered_pages:
            for raw_comment in (page_item.get("payload") or {}).get("comments") or []:
                comment = normalize_comment(raw_comment)
                if comment["cid"] and comment["cid"] not in seen_cids:
                    seen_cids.add(comment["cid"])
                    comments.append(comment)
        comments = comments[:10]

        detail = extract_video_detail(state.detail or {}) if state.detail else {}
        first_payload = (ordered_pages[0].get("payload") if ordered_pages else {}) or {}
        if not state.detail and not ordered_pages:
            raise RuntimeError("page did not expose a video detail or comment payload (invalid/expired video id)")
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
            "collected_at": datetime.now(SHANGHAI).isoformat(timespec="seconds"),
            "collection": {
                "source": "douyin_public_video_page",
                "viewer_state": "anonymous_not_logged_in",
                "comment_limit": 10,
                "pages_observed": len(ordered_pages),
                "page_meta": [page_meta_for_capture(x, i) for i, x in enumerate(ordered_pages)],
                "api_endpoint": "/aweme/v1/web/comment/list/",
                "stop_reason": "anonymous_view_limit_or_has_more_false",
                "note": "仅采集公开可见的一级评论；用户ID做哈希，不保存昵称和头像。",
            },
            "comments": comments,
        }
        if not state.detail:
            record["metadata_incomplete"] = True
            record["title"] = record["title"] or page.title()
        if not ordered_pages:
            record["comments_missing"] = True

        RAW_VIDEO_DIR.mkdir(parents=True, exist_ok=True)
        out_file = RAW_VIDEO_DIR / f"{video_id}.json"
        out_file.write_text(
            json.dumps(record, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

        if discover_related and state.related is not None:
            RELATED_DIR.mkdir(parents=True, exist_ok=True)
            related_file = RELATED_DIR / f"{video_id}.json"
            related_file.write_text(
                json.dumps(
                    {
                        "seed_id": video_id,
                        "captured_at": datetime.now(SHANGHAI).isoformat(timespec="seconds"),
                        "items": public_related_items(state.related, video_id),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

        print(
            f"[ok] {video_id} pages={len(ordered_pages)} comments={len(comments)} "
            f"total={record['comment_count']} title={(record['title'] or '')[:56]}",
            flush=True,
        )
        return record
    except Exception as exc:
        ERROR_LOG.parent.mkdir(parents=True, exist_ok=True)
        with ERROR_LOG.open("a", encoding="utf-8") as fh:
            fh.write(
                json.dumps(
                    {
                        "video_id": video_id,
                        "at": datetime.now(SHANGHAI).isoformat(timespec="seconds"),
                        "error": str(exc),
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
        print(f"[fail] {video_id}: {exc}", flush=True)
        return None
    finally:
        context.close()
        if sleep_seconds:
            time.sleep(sleep_seconds)


def read_ids(args: argparse.Namespace) -> list[str]:
    ids: list[str] = []
    if args.ids:
        ids.extend(args.ids)
    ids_file = args.ids_file
    if ids_file:
        path = Path(ids_file)
        if not path.is_absolute():
            path = ROOT / path
        from_file = [
            line.strip()
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        ]
        ids.extend(from_file)
    elif not ids and DEFAULT_IDS_FILE.exists():
        ids.extend(
            line.strip()
            for line in DEFAULT_IDS_FILE.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        )
    # Allow full URLs in seed lists by extracting the numeric video ID.
    cleaned: list[str] = []
    for item in ids:
        matches = re.findall(r"\d{15,22}", item)
        value = matches[-1] if matches else item.strip()
        if value and value not in cleaned:
            cleaned.append(value)
    return cleaned


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ids", nargs="*", help="抖音视频 ID 列表")
    parser.add_argument("--ids-file", help="每行一个视频 ID 的文件")
    parser.add_argument("--force", action="store_true", help="已有文件时也重新采集")
    parser.add_argument("--discover-related", action="store_true", help="同时保存相关推荐候选")
    parser.add_argument("--allow-media", action="store_true", help="加载图片和视频（默认不加载以节省流量）")
    parser.add_argument("--headed", action="store_true", help="显示浏览器窗口（默认无头）")
    parser.add_argument("--screenshot-dir", help="保存每次采集关键页面的截图")
    parser.add_argument("--sleep", type=float, default=2.0, help="每个视频后的礼貌间隔秒数")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    ids = read_ids(args)
    if not ids:
        print("No video ids provided and data/seeds.txt was not found.", file=sys.stderr)
        return 2
    RAW_VIDEO_DIR.mkdir(parents=True, exist_ok=True)
    screenshot_dir = Path(args.screenshot_dir) if args.screenshot_dir else None
    if screenshot_dir and not screenshot_dir.is_absolute():
        screenshot_dir = ROOT / screenshot_dir

    pending = [
        vid
        for vid in ids
        if args.force or not (RAW_VIDEO_DIR / f"{vid}.json").exists()
    ]
    print(f"ids={len(ids)} pending={len(pending)}", flush=True)
    if not pending:
        return 0
    successes = 0
    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            channel="msedge",
            headless=not args.headed,
            args=["--no-first-run", "--disable-gpu", "--disable-blink-features=AutomationControlled"],
        )
        try:
            for index, vid in enumerate(pending, start=1):
                print(f"[{index}/{len(pending)}] {vid}", flush=True)
                record = collect_one(
                    browser,
                    vid,
                    discover_related=args.discover_related,
                    allow_media=args.allow_media,
                    screenshot_dir=screenshot_dir,
                    sleep_seconds=args.sleep,
                )
                if record is not None:
                    successes += 1
        finally:
            browser.close()
    print(f"done: {successes}/{len(pending)} collected; raw dir={RAW_VIDEO_DIR}", flush=True)
    return 0 if successes == len(pending) else 1


if __name__ == "__main__":
    raise SystemExit(main())
