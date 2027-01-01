"""Accessible domain candidate pool for the local custom-task feature.

Anonymous Douyin search currently lands on a captcha middle page in the test
environment. We therefore do not bypass it. Domain mode uses a defensible,
transparent candidate pool:
  * baseline videos tagged with the matched domain;
  * their public related-recommendation videos (cached or fetched anonymously);
  * sorted by like_count, with explicit manual candidate confirmation.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable

from .collector import Cancelled, check_cancel, emit, fetch_related_items
from .config import MAX_CANDIDATES, RAW_RELATED_DIR
from .database import connect

ProgressCallback = Callable[[dict[str, Any]], None]

DOMAIN_TERMS: dict[str, list[str]] = {
    "健身跟练": ["健身", "跟练", "有氧", "燃脂", "拉伸", "瑜伽", "锻炼", "健身操", "减肥操", "塑形", "运动"],
    "舞蹈艺术": ["舞蹈", "跳舞", "编舞", "舞姿", "芭蕾", "中国舞", "现代舞", "街舞", "民族舞", "广场舞", "古典舞"],
    "科技AI": ["ai", "人工智能", "大模型", "科技", "智能", "机器人", "芯片", "算力", "编程", "开源", "gpt", "claude", "openai", "prompt", "提示词"],
    "手工创意": ["手工", "手作", "diy", "钩针", "编织", "折纸", "拼豆", "粘土", "教程", "创意", "制作"],
    "影视音乐": ["影视", "电影", "音乐", "歌曲", "歌手", "演唱", "电视剧", "短剧", "预告", "配乐", "原声", "演员"],
    "人文旅行": ["人文", "历史", "文化", "旅行", "旅游", "风景", "古城", "博物馆", "非遗", "地理", "考古", "山河"],
    "生活娱乐": ["生活", "娱乐", "日常", "搞笑", "校园", "家庭", "萌娃", "挑战", "vlog"],
    "美食": ["美食", "好吃", "做饭", "烹饪", "菜谱", "下饭", "火锅", "牛肉", "面", "饭", "烘焙", "零食"],
    "萌宠": ["萌宠", "宠物", "猫", "狗", "兔子", "猫咪", "狗狗", "仓鼠", "小动物"],
}

DOMAIN_ALIASES: dict[str, list[str]] = {
    "健身跟练": ["健身", "跟练", "健身操", "运动健身"],
    "舞蹈艺术": ["舞蹈", "跳舞", "编舞", "广场舞", "民族舞", "芭蕾"],
    "科技AI": ["ai", "人工智能", "科技", "大模型", "智能"],
    "手工创意": ["手工", "手作", "diy", "手作教程"],
    "影视音乐": ["影视", "音乐", "电影", "歌曲"],
    "人文旅行": ["人文", "旅行", "文旅", "历史文化", "旅游"],
    "生活娱乐": ["生活", "娱乐", "搞笑", "日常"],
    "美食": ["美食", "做饭", "烹饪", "菜谱", "烘焙"],
    "萌宠": ["萌宠", "宠物", "猫", "狗", "小动物"],
}


def match_domain(keyword: str) -> str | None:
    word = (keyword or "").strip()
    if not word:
        return None
    low = word.lower()
    if word in DOMAIN_TERMS:
        return word
    for category, aliases in DOMAIN_ALIASES.items():
        if low in {alias.lower() for alias in aliases}:
            return category
    return None


def _candidate_from_row(row: dict[str, Any], origin: str) -> dict[str, Any]:
    try:
        hashtags = json.loads(row.get("hashtags_json") or "[]")
    except (TypeError, json.JSONDecodeError):
        hashtags = []
    return {
        "video_id": str(row.get("video_id") or ""),
        "url": row.get("url") or f"https://www.douyin.com/video/{row.get('video_id')}",
        "title": row.get("title") or "",
        "author": row.get("author") or "",
        "author_follower_count": int(row.get("author_follower_count") or 0),
        "publish_time": row.get("publish_time"),
        "duration_ms": int(row.get("duration_ms") or 0),
        "hashtags": hashtags,
        "cover_url": row.get("cover_url"),
        "like_count": int(row.get("like_count") or 0),
        "comment_count": int(row.get("comment_count") or 0),
        "share_count": int(row.get("share_count") or 0),
        "collect_count": int(row.get("collect_count") or 0),
        "origin": origin,
    }


def _matches(text: str, terms: list[str]) -> bool:
    low = (text or "").lower()
    return any(term.lower() in low for term in terms if term)


def discover_domain_candidates(
    keyword: str,
    options: dict[str, Any],
    *,
    baseline_db_path: str | Path,
    related_dir: str | Path = RAW_RELATED_DIR,
    progress: ProgressCallback | None = None,
    cancel_event=None,
    fetch_related: Callable = fetch_related_items,
) -> dict[str, Any]:
    keyword = (keyword or "").strip()
    if not keyword:
        raise ValueError("请输入一个领域关键词")
    emit(progress, stage="正在整理领域候选", message=f"匹配领域：{keyword}", current=0, total=0)
    matched = match_domain(keyword)
    connection = connect(baseline_db_path)
    try:
        rows = [dict(row) for row in connection.execute("SELECT * FROM videos ORDER BY like_count DESC, video_id")]
    finally:
        connection.close()
    if not rows:
        raise ValueError("基线数据库中没有可用于候选池的视频")

    if matched:
        category_label = matched
        terms = DOMAIN_TERMS.get(matched, [keyword])
        seeds = [row for row in rows if row.get("category") == matched]
    else:
        category_label = keyword
        terms = [keyword]
        seeds = [
            row
            for row in rows
            if _matches(
                f"{row.get('title') or ''} {row.get('hashtags_json') or ''}",
                terms,
            )
        ]
        if not seeds:
            available = "、".join(sorted(DOMAIN_TERMS))
            raise ValueError(
                f"未找到与“{keyword}”相关的匿名可访问种子视频。"
                f"抖音搜索页当前需要登录或验证码，不使用绕过方式；请改用以下领域之一：{available}，"
                "或改用“视频列表”手动粘贴候选视频链接。"
            )

    seeds.sort(key=lambda row: (int(row.get("like_count") or 0), str(row.get("publish_time") or "")), reverse=True)
    candidates: dict[str, dict[str, Any]] = {}
    for row in seeds:
        candidate = _candidate_from_row(row, "baseline_domain")
        if candidate["video_id"]:
            candidates[candidate["video_id"]] = candidate

    related_dir = Path(related_dir)
    missing_seed_ids: list[str] = []
    # Use cached public related recommendations first.
    for row in seeds[:10]:
        seed_id = str(row["video_id"])
        path = related_dir / f"{seed_id}.json"
        if path.exists():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            for item in data.get("items") or []:
                video_id = str(item.get("video_id") or "")
                if not video_id or video_id in candidates:
                    continue
                if not _matches(f"{item.get('title') or ''}", terms):
                    continue
                candidate = {
                    "video_id": video_id,
                    "url": f"https://www.douyin.com/video/{video_id}",
                    "title": item.get("title") or "",
                    "author": item.get("author") or "",
                    "author_follower_count": 0,
                    "publish_time": item.get("publish_time"),
                    "duration_ms": 0,
                    "hashtags": [],
                    "cover_url": None,
                    "like_count": int(item.get("like_count") or 0),
                    "comment_count": int(item.get("comment_count") or 0),
                    "share_count": int(item.get("share_count") or 0),
                    "collect_count": 0,
                    "origin": "related_public",
                }
                candidates[video_id] = candidate
        else:
            missing_seed_ids.append(seed_id)

    # On a fresh clone the ignored raw cache is absent. Fetch public related
    # recommendations for a few high-like seeds as a live fallback.
    fetched_count = 0
    for seed_id in missing_seed_ids[:3]:
        check_cancel(cancel_event)
        emit(
            progress,
            stage="正在整理领域候选",
            message=f"读取公开相关推荐：{seed_id}",
            current=fetched_count,
            total=min(3, len(missing_seed_ids)),
        )
        try:
            items = fetch_related(seed_id, cancel_event=cancel_event)
        except Cancelled:
            raise
        except Exception:
            items = []
        fetched_count += 1
        for item in items:
            video_id = str(item.get("video_id") or "")
            if not video_id or video_id in candidates:
                continue
            if not _matches(f"{item.get('title') or ''} {' '.join(item.get('hashtags') or [])}", terms):
                continue
            candidate = dict(item)
            candidate["origin"] = "related_public"
            candidates[video_id] = candidate

    limit = max(1, min(MAX_CANDIDATES, int(options.get("candidate_limit") or 20)))
    ordered = sorted(
        candidates.values(),
        key=lambda item: (
            int(item.get("like_count") or 0),
            str(item.get("publish_time") or ""),
            item["video_id"],
        ),
        reverse=True,
    )[:limit]
    if not ordered:
        raise ValueError("没有找到可用的领域候选视频，请改用“视频列表”手动粘贴链接")
    emit(progress, stage="候选视频已找到", message=f"按点赞数整理出 {len(ordered)} 个候选视频", current=len(ordered), total=len(ordered))
    return {
        "candidates": ordered,
        "title": f"领域候选 · {category_label}",
        "source": "domain_seed_and_related",
        "category_label": category_label,
        "warnings": [
            "匿名搜索页在当前环境会触发验证码；领域候选来自当前可访问的种子视频及其公开相关推荐，并非全平台高赞排行榜。",
            "候选按已获取的点赞数排序，确认后才会采集评论；高赞评论筛选仅针对已采集评论。",
        ],
    }
