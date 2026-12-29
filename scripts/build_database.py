#!/usr/bin/env python
"""把采集层 JSON 清洗、分析并写入 SQLite。

处理链路：
    data/raw/videos/*.json
        -> 评论清洗（去 URL/@/表情 token/标点）
        -> SnowNLP + 表情规则情感分析
        -> TF-IDF 关键词 + KMeans 主题聚类
        -> data/douyin_insight.db（raw_comments / comments / videos / topics）
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

import jieba

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from douyin_insight.config import (  # noqa: E402
    COVER_DIR,
    DB_PATH,
    RAW_VIDEO_DIR,
    SELECTION_FILE,
)
from douyin_insight.database import connect, create_schema  # noqa: E402
from douyin_insight.sentiment import classify_sentiment  # noqa: E402
from douyin_insight.text_clean import clean_text, extract_emoji_tokens, is_meaningful  # noqa: E402
from douyin_insight.topics import fit_topics, tfidf_keywords  # noqa: E402

jieba.setLogLevel("WARN")
SHANGHAI_FORMAT = "%Y-%m-%dT%H:%M:%S%z"
CATEGORY_LABELS = {
    "fitness_dance": "健身舞蹈",
    "food": "美食",
    "travel": "旅行风光",
    "pet": "萌宠",
    "film_music": "影视音乐",
    "tech_ai": "科技AI",
    "history_culture": "历史文化",
    "life": "生活日常",
    "game_sports": "游戏体育",
    "other": "其他",
}


def load_selection(path: Path) -> dict[str, dict[str, Any]]:
    if not path.exists():
        return {}
    raw = json.loads(path.read_text(encoding="utf-8"))
    items = raw.get("videos", raw) if isinstance(raw, dict) else raw
    mapping: dict[str, dict[str, Any]] = {}
    if isinstance(items, list):
        for item in items:
            if isinstance(item, str):
                mapping[item] = {"include": True}
            elif isinstance(item, dict) and item.get("video_id"):
                mapping[str(item["video_id"])] = item
    elif isinstance(items, dict):
        for video_id, info in items.items():
            mapping[str(video_id)] = info if isinstance(info, dict) else {"include": True}
    return mapping


def find_cover(video_id: str) -> str | None:
    if not COVER_DIR.exists():
        return None
    for suffix in (".jpg", ".jpeg", ".webp", ".png"):
        if (COVER_DIR / f"{video_id}{suffix}").exists():
            return f"covers/{video_id}{suffix}"
    return None


def parse_time_fields(created_at: str | None) -> tuple[str | None, int | None, int | None]:
    if not created_at:
        return None, None, None
    try:
        dt = datetime.fromisoformat(created_at)
    except ValueError:
        return None, None, None
    return dt.date().isoformat(), dt.hour, dt.weekday()


def read_raw_videos(selection: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    files = sorted(RAW_VIDEO_DIR.glob("*.json"))
    records: list[dict[str, Any]] = []
    for path in files:
        record = json.loads(path.read_text(encoding="utf-8"))
        video_id = str(record.get("video_id") or path.stem)
        if selection:
            info = selection.get(video_id)
            if not info or not info.get("include", True):
                continue
            record["category"] = info.get("category") or "other"
        else:
            record["category"] = "other"
        record["category_label"] = CATEGORY_LABELS.get(record["category"], record["category"])
        if record.get("comments"):
            records.append(record)
    if selection:
        order = {
            video_id: i for i, video_id in enumerate(selection.keys())
        }
        records.sort(key=lambda r: order.get(str(r["video_id"]), 99999))
    return records


def build(
    db_path: Path = DB_PATH,
    selection_path: Path = SELECTION_FILE,
    *,
    n_clusters: int = 5,
    verbose: bool = True,
) -> dict[str, Any]:
    selection = load_selection(selection_path)
    videos = read_raw_videos(selection)
    if not videos:
        raise SystemExit("No raw videos with comments were found. Run crawl_douyin.py first.")

    # ---------- 1) 清洗 + 单条情感 ----------
    clean_rows: list[dict[str, Any]] = []
    raw_rows: list[dict[str, Any]] = []
    for video in videos:
        for order, comment in enumerate(video.get("comments") or [], start=1):
            text_raw = comment.get("text_raw") or ""
            emoji_tokens = extract_emoji_tokens(text_raw)
            text_clean = clean_text(text_raw)
            meaningful = is_meaningful(text_clean)
            result = classify_sentiment(text_clean, emoji_tokens)
            date, hour, weekday = parse_time_fields(comment.get("created_at"))
            raw_rows.append(
                {
                    "cid": str(comment.get("cid") or f"{video['video_id']}-{order}"),
                    "video_id": str(video["video_id"]),
                    "crawl_order": order,
                    "text_raw": text_raw,
                    "like_count": int(comment.get("like_count") or 0),
                    "reply_count": int(comment.get("reply_count") or 0),
                    "ip_label": comment.get("ip_label") or "",
                    "create_time": int(comment.get("create_time") or 0),
                    "created_at": comment.get("created_at"),
                    "user_hash": comment.get("user_hash") or "",
                    "is_author_digged": int(bool(comment.get("is_author_digged"))),
                }
            )
            clean_rows.append(
                {
                    "cid": str(comment.get("cid") or f"{video['video_id']}-{order}"),
                    "video_id": str(video["video_id"]),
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
                    "topic_id": 0,
                    "topic_label": "表情/短评",
                    "topic_terms_json": "[]",
                }
            )

    # ---------- 2) 主题聚类（只对长度 >= 4 的有效文本） ----------
    texts = [row["text_clean"] for row in clean_rows]
    topic_objs, assignment = fit_topics(texts, n_clusters=n_clusters)
    for doc_idx, (topic_id, label) in assignment.items():
        topic_obj = next(t for t in topic_objs if t.topic_id == topic_id)
        clean_rows[doc_idx]["topic_id"] = topic_id
        clean_rows[doc_idx]["topic_label"] = label
        clean_rows[doc_idx]["topic_terms_json"] = json.dumps(
            [{"word": w, "weight": weight} for w, weight in topic_obj.terms],
            ensure_ascii=False,
        )
    topics = [
        {
            "topic_id": 0,
            "label": "表情/短评",
            "terms_json": json.dumps(
                [{"word": "表情符号", "weight": 0.0}, {"word": "短评", "weight": 0.0}],
                ensure_ascii=False,
            ),
            "comment_count": sum(1 for r in clean_rows if r["topic_id"] == 0),
        }
    ]
    topics.extend(
        {
            "topic_id": t.topic_id,
            "label": t.label,
            "terms_json": json.dumps(
                [{"word": w, "weight": weight} for w, weight in t.terms],
                ensure_ascii=False,
            ),
            "comment_count": sum(1 for r in clean_rows if r["topic_id"] == t.topic_id),
        }
        for t in topic_objs
    )

    # ---------- 3) 写入数据库 ----------
    db_path.parent.mkdir(parents=True, exist_ok=True)
    # WAL 文件可能残留，重建前删除整个库与旁路文件。
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(db_path) + suffix)
        if p.exists():
            p.unlink()
    connection = connect(db_path)
    create_schema(connection)
    connection.executemany(
        """
        INSERT INTO videos (
            video_id, url, title, author, author_follower_count, publish_time, duration_ms,
            hashtags_json, category, cover_url, cover_file, like_count, comment_count,
            share_count, collect_count, collected_at, collected_count, pages_observed, page_meta_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                str(v["video_id"]),
                v.get("url") or f"https://www.douyin.com/video/{v['video_id']}",
                v.get("title") or "",
                v.get("author") or "",
                int(v.get("author_follower_count") or 0),
                v.get("publish_time"),
                int(v.get("duration_ms") or 0),
                json.dumps(v.get("hashtags") or [], ensure_ascii=False),
                v.get("category_label") or "其他",
                v.get("cover_url"),
                find_cover(str(v["video_id"])),
                int(v.get("like_count") or 0),
                int(v.get("comment_count") or 0),
                int(v.get("share_count") or 0),
                int(v.get("collect_count") or 0),
                v.get("collected_at"),
                len(v.get("comments") or []),
                int((v.get("collection") or {}).get("pages_observed") or 0),
                json.dumps((v.get("collection") or {}).get("page_meta") or [], ensure_ascii=False),
            )
            for v in videos
        ],
    )
    connection.executemany(
        """
        INSERT INTO raw_comments (
            cid, video_id, crawl_order, text_raw, like_count, reply_count, ip_label,
            create_time, created_at, user_hash, is_author_digged
        ) VALUES (:cid, :video_id, :crawl_order, :text_raw, :like_count, :reply_count, :ip_label,
                  :create_time, :created_at, :user_hash, :is_author_digged)
        """,
        raw_rows,
    )
    connection.executemany(
        """
        INSERT INTO comments (
            cid, video_id, text_raw, text_clean, char_count, is_meaningful, emoji_tokens_json,
            like_count, reply_count, ip_label, created_at, date, hour, weekday, user_hash,
            sentiment, sentiment_score, snow_probability, emoji_score, sentiment_method,
            topic_id, topic_label, topic_terms_json
        ) VALUES (
            :cid, :video_id, :text_raw, :text_clean, :char_count, :is_meaningful, :emoji_tokens_json,
            :like_count, :reply_count, :ip_label, :created_at, :date, :hour, :weekday, :user_hash,
            :sentiment, :sentiment_score, :snow_probability, :emoji_score, :sentiment_method,
            :topic_id, :topic_label, :topic_terms_json
        )
        """,
        clean_rows,
    )
    connection.executemany(
        "INSERT INTO topics (topic_id, label, terms_json, comment_count) VALUES (?, ?, ?, ?)",
        [(t["topic_id"], t["label"], t["terms_json"], t["comment_count"]) for t in topics],
    )

    meaningful_texts = [r["text_clean"] for r in clean_rows if r["is_meaningful"]]
    keywords = tfidf_keywords(meaningful_texts, top_k=80)
    sentiment_counts = Counter(r["sentiment"] for r in clean_rows)
    sentiment_methods = Counter(r["sentiment_method"] for r in clean_rows)
    build_at = datetime.now().astimezone().isoformat(timespec="seconds")
    meta = {
        "build_at": build_at,
        "schema_version": "1.0",
        "source": "抖音公开视频详情页（匿名视图）",
        "privacy": "评论用户ID使用SHA-256截断哈希；不保存昵称、头像、sec_uid。",
        "anonymous_limit": "未登录时每个视频最多可见10条一级评论，本项目按视频分层抽样。",
        "videos": str(len(videos)),
        "comments": str(len(clean_rows)),
        "meaningful_comments": str(len(meaningful_texts)),
        "sentiment_counts": json.dumps(sentiment_counts, ensure_ascii=False),
        "sentiment_methods": json.dumps(sentiment_methods, ensure_ascii=False),
        "topic_count": str(len(topics)),
        "global_keywords": json.dumps(keywords, ensure_ascii=False),
        "collection_caveat": "匿名页面仅展示部分最新评论，数据结论仅代表该可见样本，不代表全部评论总体。",
    }
    connection.executemany(
        "INSERT INTO meta (key, value) VALUES (?, ?)",
        list(meta.items()),
    )
    connection.commit()

    if verbose:
        print(f"videos={len(videos)} raw_comments={len(raw_rows)} clean_comments={len(clean_rows)}")
        print(f"meaningful={len(meaningful_texts)} sentiments={dict(sentiment_counts)}")
        print(f"topics={[(t['topic_id'], t['label'], t['comment_count']) for t in topics]}")
        print(f"top keywords={keywords[:12]}")
        print(f"database={db_path}")
    connection.close()
    return {
        "videos": len(videos),
        "comments": len(clean_rows),
        "meaningful": len(meaningful_texts),
        "sentiments": dict(sentiment_counts),
        "topics": topics,
        "keywords": keywords,
        "build_at": build_at,
    }


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=DB_PATH)
    parser.add_argument("--selection", type=Path, default=SELECTION_FILE)
    parser.add_argument("--clusters", type=int, default=5)
    return parser.parse_args()


if __name__ == "__main__":
    args = parse_args()
    build(args.db, args.selection, n_clusters=args.clusters)
