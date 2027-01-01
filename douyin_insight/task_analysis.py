"""Build an isolated SQLite database for one custom collection task.

The task database deliberately mirrors the baseline schema so the existing
dashboard payload, comment API and AI module can be reused. Runtime task
databases live under ``data/tasks/`` and are never committed to Git.
"""

from __future__ import annotations

import json
import sqlite3
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

from .database import connect, create_schema
from .sentiment import classify_sentiment
from .text_clean import clean_text, extract_emoji_tokens, is_meaningful
from .topics import tfidf_keywords


def parse_time_fields(created_at: str | None) -> tuple[str | None, int | None, int | None]:
    if not created_at:
        return None, None, None
    try:
        dt = datetime.fromisoformat(created_at)
    except ValueError:
        return None, None, None
    return dt.date().isoformat(), dt.hour, dt.weekday()


def _ensure_extra_columns(connection: sqlite3.Connection) -> None:
    for table in ("comments", "raw_comments"):
        existing = {row["name"] for row in connection.execute(f"PRAGMA table_info({table})")}
        if "is_reply" not in existing:
            connection.execute(f"ALTER TABLE {table} ADD COLUMN is_reply INTEGER DEFAULT 0")
        if "parent_cid" not in existing:
            connection.execute(f"ALTER TABLE {table} ADD COLUMN parent_cid TEXT")


def _merge_records(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    merged: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for raw in records:
        video_id = str(raw.get("video_id") or "").strip()
        if not video_id:
            continue
        if video_id not in merged:
            item = dict(raw)
            item["comments"] = list(raw.get("comments") or [])
            item["replies"] = list(raw.get("replies") or [])
            merged[video_id] = item
            order.append(video_id)
        else:
            item = merged[video_id]
            item["comments"].extend(raw.get("comments") or [])
            item["replies"].extend(raw.get("replies") or [])
            for key in ("title", "author", "cover_url", "like_count", "comment_count"):
                if not item.get(key) and raw.get(key):
                    item[key] = raw[key]
    return [merged[video_id] for video_id in order]


def _unique_comments(records: list[dict[str, Any]]) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """Flatten top-level comments and replies while de-duplicating by cid."""
    rows: list[tuple[dict[str, Any], dict[str, Any]]] = []
    seen: set[str] = set()
    for record in records:
        for comment in record.get("comments") or []:
            cid = str(comment.get("cid") or "")
            if not cid or cid in seen:
                continue
            seen.add(cid)
            rows.append((record, {**comment, "is_reply": 0, "parent_cid": ""}))
        for reply in record.get("replies") or []:
            cid = str(reply.get("cid") or "")
            if not cid or cid in seen:
                continue
            seen.add(cid)
            rows.append((record, {**reply, "is_reply": 1, "parent_cid": reply.get("parent_cid") or ""}))
    return rows


def build_task_database(
    records: list[dict[str, Any]],
    options: dict[str, Any],
    *,
    task_id: str,
    label: str,
    db_path: str | Path,
) -> dict[str, Any]:
    """Create a self-contained task DB and return a compact summary."""
    records = _merge_records(records)
    if not records:
        raise ValueError("没有可写入任务数据库的视频记录")

    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    for suffix in ("", "-wal", "-shm"):
        sidecar = Path(str(db_path) + suffix)
        if sidecar.exists():
            sidecar.unlink()

    comments = _unique_comments(records)
    category = str(options.get("category_label") or "自定义视频").strip()[:60] or "自定义视频"
    build_at = datetime.now().astimezone().isoformat(timespec="seconds")

    connection = connect(db_path)
    create_schema(connection)
    _ensure_extra_columns(connection)

    # ---------- clean + classify + prepare rows ----------
    raw_rows: list[dict[str, Any]] = []
    clean_rows: list[dict[str, Any]] = []
    per_video_counts: Counter[str] = Counter()
    for order, (record, comment) in enumerate(comments, start=1):
        video_id = str(record["video_id"])
        cid = str(comment.get("cid") or "")
        text_raw = comment.get("text_raw") or ""
        emoji_tokens = extract_emoji_tokens(text_raw)
        text_clean = clean_text(text_raw)
        meaningful = is_meaningful(text_clean)
        result = classify_sentiment(text_clean, emoji_tokens)
        date, hour, weekday = parse_time_fields(comment.get("created_at"))
        per_video_counts[video_id] += 1
        reply_fields = {
            "is_reply": int(comment.get("is_reply") or 0),
            "parent_cid": comment.get("parent_cid") or "",
        }
        raw_rows.append(
            {
                "cid": cid,
                "video_id": video_id,
                "crawl_order": order,
                "text_raw": text_raw,
                "like_count": int(comment.get("like_count") or 0),
                "reply_count": int(comment.get("reply_count") or 0),
                "ip_label": comment.get("ip_label") or "",
                "create_time": int(comment.get("create_time") or 0),
                "created_at": comment.get("created_at"),
                "user_hash": comment.get("user_hash") or "",
                "is_author_digged": int(bool(comment.get("is_author_digged"))),
                **reply_fields,
            }
        )
        clean_rows.append(
            {
                "cid": cid,
                "video_id": video_id,
                "text_raw": text_raw,
                "text_clean": text_clean,
                "char_count": len(text_clean),
                "is_meaningful": int(meaningful),
                "emoji_tokens_json": json.dumps(emoji_tokens, ensure_ascii=False),
                "like_count": int(comment.get("like_count") or 0),
                "reply_count": int(comment.get("reply_count") or 0),
                "ip_label": comment.get("ip_label") or "",
                "created_at": comment.get("created_at"),
                "date": date,
                "hour": hour,
                "weekday": weekday,
                "user_hash": comment.get("user_hash") or "",
                "sentiment": result.label,
                "sentiment_score": result.probability,
                "snow_probability": result.snow_probability,
                "emoji_score": result.emoji_score,
                "sentiment_method": result.method,
                **reply_fields,
            }
        )

    video_params = []
    for record in records:
        video_id = str(record["video_id"])
        collection = record.get("collection") or {}
        raw_count = per_video_counts[video_id]
        video_params.append(
            (
                video_id,
                record.get("url") or f"https://www.douyin.com/video/{video_id}",
                record.get("title") or "",
                record.get("author") or "",
                int(record.get("author_follower_count") or 0),
                record.get("publish_time"),
                int(record.get("duration_ms") or 0),
                json.dumps(record.get("hashtags") or [], ensure_ascii=False),
                category,
                record.get("cover_url"),
                record.get("cover_file"),
                int(record.get("like_count") or 0),
                int(record.get("comment_count") or 0),
                int(record.get("share_count") or 0),
                int(record.get("collect_count") or 0),
                record.get("collected_at"),
                raw_count,
                int(collection.get("pages_observed") or 0),
                json.dumps(collection.get("page_meta") or [], ensure_ascii=False),
            )
        )

    connection.executemany(
        """
        INSERT INTO videos (
            video_id, url, title, author, author_follower_count, publish_time, duration_ms,
            hashtags_json, category, cover_url, cover_file, like_count, comment_count,
            share_count, collect_count, collected_at, collected_count, pages_observed, page_meta_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        video_params,
    )
    connection.executemany(
        """
        INSERT INTO raw_comments (
            cid, video_id, crawl_order, text_raw, like_count, reply_count, ip_label,
            create_time, created_at, user_hash, is_author_digged, is_reply, parent_cid
        ) VALUES (:cid, :video_id, :crawl_order, :text_raw, :like_count, :reply_count, :ip_label,
                  :create_time, :created_at, :user_hash, :is_author_digged, :is_reply, :parent_cid)
        """,
        raw_rows,
    )
    connection.executemany(
        """
        INSERT INTO comments (
            cid, video_id, text_raw, text_clean, char_count, is_meaningful, emoji_tokens_json,
            like_count, reply_count, ip_label, created_at, date, hour, weekday, user_hash,
            sentiment, sentiment_score, snow_probability, emoji_score, sentiment_method,
            is_reply, parent_cid
        ) VALUES (
            :cid, :video_id, :text_raw, :text_clean, :char_count, :is_meaningful, :emoji_tokens_json,
            :like_count, :reply_count, :ip_label, :created_at, :date, :hour, :weekday, :user_hash,
            :sentiment, :sentiment_score, :snow_probability, :emoji_score, :sentiment_method,
            :is_reply, :parent_cid
        )
        """,
        clean_rows,
    )

    meaningful_rows = [row for row in clean_rows if row["is_meaningful"]]
    keywords = tfidf_keywords([row["text_clean"] for row in meaningful_rows], top_k=80)
    sentiment_counts = Counter(row["sentiment"] for row in clean_rows)
    sentiment_methods = Counter(row["sentiment_method"] for row in clean_rows)
    reply_count = sum(1 for row in clean_rows if row["is_reply"])
    top_level_count = len(clean_rows) - reply_count

    include_replies = bool(options.get("include_replies"))
    viewer_mode = "authenticated" if options.get("viewer_mode") == "authenticated" else "anonymous"
    comment_limit = int(
        options.get("max_comments")
        or (30 if viewer_mode == "authenticated" else 10)
    )
    meta = {
        "build_at": build_at,
        "schema_version": "1.1",
        "source": (
            "自定义采集任务：抖音公开视频页（本机登录态只读视图）"
            if viewer_mode == "authenticated"
            else "自定义采集任务：抖音公开视频页（匿名视图）"
        ),
        "privacy": "评论用户ID使用SHA-256截断哈希；不保存昵称、头像、sec_uid或登录Cookie。",
        "viewer_mode": viewer_mode,
        "viewer_state": (
            "authenticated_local_session"
            if viewer_mode == "authenticated"
            else "anonymous_not_logged_in"
        ),
        "comment_limit": str(comment_limit),
        "anonymous_limit": (
            "本任务使用你本人授权并保存在项目外的本机登录态，只读访问公开视频评论；"
            "每个视频保留的一级评论不会超过任务设置的上限。"
            if viewer_mode == "authenticated"
            else "未登录时每个视频最多可见约10条一级评论；本任务在公开可见范围内采集。"
        ),
        "task_id": task_id,
        "task_label": label,
        "scope_label": label,
        "include_replies": "1" if include_replies else "0",
        "reply_limit": str(int(options.get("reply_limit") or 30)),
        "min_likes": "" if options.get("min_likes") is None else str(options.get("min_likes")),
        "top_per_video": "" if options.get("top_per_video") is None else str(options.get("top_per_video")),
        "category_label": category,
        "videos": str(len(records)),
        "comments": str(len(clean_rows)),
        "top_level_comments": str(top_level_count),
        "reply_comments": str(reply_count),
        "meaningful_comments": str(len(meaningful_rows)),
        "sentiment_counts": json.dumps(sentiment_counts, ensure_ascii=False),
        "sentiment_methods": json.dumps(sentiment_methods, ensure_ascii=False),
        "global_keywords": json.dumps(keywords, ensure_ascii=False),
        "collection_caveat": "任务结果只代表本次公开可见评论样本，不代表平台全量评论；高赞筛选针对已采集评论。",
        "ai_insights": "0",
        "task_options": json.dumps(options, ensure_ascii=False),
    }
    connection.executemany("INSERT INTO meta (key, value) VALUES (?, ?)", list(meta.items()))
    connection.commit()
    connection.close()
    return {
        "videos": len(records),
        "comments": len(clean_rows),
        "top_level_comments": top_level_count,
        "reply_comments": reply_count,
        "meaningful": len(meaningful_rows),
        "sentiments": dict(sentiment_counts),
        "keywords": keywords[:12],
        "build_at": build_at,
        "category": category,
    }
