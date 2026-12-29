#!/usr/bin/env python
"""抖音视频评论数据分析可视化系统 —— Flask Web 应用。

页面：/（静态 Vue 3 + ECharts 看板）
API：/api/dashboard、/api/videos、/api/comments、/api/insights 等
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from collections import OrderedDict
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Any

from flask import Flask, abort, jsonify, request, send_from_directory

from douyin_insight.ai import (
    AIUnavailable,
    generate_insight,
    load_insight,
    resolve_scope,
    scope_from_filters,
)
from douyin_insight.config import DB_PATH, STATIC_DIR
from douyin_insight.database import connect
from douyin_insight.text_clean import is_meaningful
from douyin_insight.topics import tfidf_keywords

FILTER_KEYS = ("category", "video_id", "sentiment", "start", "end")
SENTIMENT_LABELS = {"positive": "正向", "neutral": "中性", "negative": "负向"}
_DASHBOARD_CACHE: "OrderedDict[tuple, dict[str, Any]]" = OrderedDict()
_DASHBOARD_CACHE_LOCK = threading.Lock()
_DASHBOARD_CACHE_LIMIT = 64


def _clean_filter(value: str | None) -> str | None:
    if value is None:
        return None
    value = value.strip()
    if not value or value in {"all", "全部", "不限"}:
        return None
    return value


def _like_pattern(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _where(
    *,
    category: str | None = None,
    video_id: str | None = None,
    sentiment: str | None = None,
    start: str | None = None,
    end: str | None = None,
    q: str | None = None,
) -> tuple[str, list[Any]]:
    clauses = ["1 = 1"]
    params: list[Any] = []
    if category:
        clauses.append("v.category = ?")
        params.append(category)
    if video_id:
        clauses.append("c.video_id = ?")
        params.append(video_id)
    if sentiment in SENTIMENT_LABELS:
        clauses.append("c.sentiment = ?")
        params.append(sentiment)
    if start:
        clauses.append("c.date >= ?")
        params.append(start)
    if end:
        clauses.append("c.date <= ?")
        params.append(end)
    if q:
        clauses.append("(c.text_raw LIKE ? ESCAPE '\\' OR c.text_clean LIKE ? ESCAPE '\\')")
        pattern = _like_pattern(q)
        params.extend([pattern, pattern])
    return " AND ".join(clauses), params


def _pct(part: int, total: int) -> float:
    return round(part / total * 100, 1) if total else 0.0


def _video_rows(connection: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = connection.execute(
        """
        SELECT
            v.video_id, v.url, v.title, v.author, v.author_follower_count,
            v.publish_time, v.duration_ms, v.hashtags_json, v.category,
            v.cover_file, v.like_count, v.comment_count, v.share_count,
            v.collect_count, v.collected_count, v.pages_observed,
            COUNT(c.cid) AS sample_count,
            COALESCE(SUM(CASE WHEN c.sentiment = 'positive' THEN 1 ELSE 0 END), 0) AS positive_count,
            COALESCE(SUM(CASE WHEN c.sentiment = 'negative' THEN 1 ELSE 0 END), 0) AS negative_count,
            COALESCE(SUM(CASE WHEN c.is_meaningful = 1 THEN 1 ELSE 0 END), 0) AS meaningful_count,
            COALESCE(SUM(c.like_count), 0) AS sample_likes,
            COALESCE(AVG(c.sentiment_score), 0.5) AS avg_sentiment
        FROM videos v
        LEFT JOIN comments c ON c.video_id = v.video_id
        GROUP BY v.video_id
        ORDER BY sample_count DESC, v.like_count DESC, v.video_id
        """
    ).fetchall()
    videos: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        item["hashtags"] = json.loads(item.pop("hashtags_json") or "[]")
        item["cover"] = f"/static/{item['cover_file']}" if item.get("cover_file") else None
        sample_count = int(item.get("sample_count") or 0)
        positive = int(item.get("positive_count") or 0)
        negative = int(item.get("negative_count") or 0)
        item["positive_rate"] = _pct(positive, sample_count)
        item["negative_rate"] = _pct(negative, sample_count)
        item["avg_sentiment"] = round(float(item.get("avg_sentiment") or 0.5), 4)
        videos.append(item)
    return videos


def _meta(connection: sqlite3.Connection) -> dict[str, Any]:
    meta: dict[str, Any] = {}
    for row in connection.execute("SELECT key, value FROM meta").fetchall():
        key, value = row["key"], row["value"]
        if key in {"global_keywords", "sentiment_counts", "sentiment_methods"}:
            try:
                meta[key] = json.loads(value)
            except (TypeError, json.JSONDecodeError):
                meta[key] = value
        else:
            meta[key] = value
    return meta


def dashboard_payload(connection: sqlite3.Connection, args: dict[str, str | None]) -> dict[str, Any]:
    where, params = _where(
        category=args.get("category"),
        video_id=args.get("video_id"),
        sentiment=args.get("sentiment"),
        start=args.get("start"),
        end=args.get("end"),
    )
    base_join = "FROM comments c JOIN videos v ON c.video_id = v.video_id WHERE " + where
    kpi = connection.execute(
        f"""
        SELECT
            COUNT(*) AS comments,
            COUNT(DISTINCT c.video_id) AS videos,
            COALESCE(SUM(c.is_meaningful), 0) AS meaningful,
            COALESCE(SUM(CASE WHEN c.sentiment = 'positive' THEN 1 ELSE 0 END), 0) AS positive,
            COALESCE(SUM(CASE WHEN c.sentiment = 'neutral' THEN 1 ELSE 0 END), 0) AS neutral,
            COALESCE(SUM(CASE WHEN c.sentiment = 'negative' THEN 1 ELSE 0 END), 0) AS negative,
            COALESCE(SUM(c.like_count), 0) AS likes,
            COALESCE(AVG(c.sentiment_score), 0.5) AS avg_sentiment,
            COUNT(DISTINCT CASE WHEN c.ip_label <> '' THEN c.ip_label END) AS regions,
            MIN(c.date) AS first_date,
            MAX(c.date) AS last_date
        FROM comments c JOIN videos v ON c.video_id = v.video_id
        WHERE {where}
        """,
        params,
    ).fetchone()
    total = int(kpi["comments"] or 0)
    positive, neutral, negative = int(kpi["positive"]), int(kpi["neutral"]), int(kpi["negative"])
    kpis = {
        "videos": int(kpi["videos"] or 0),
        "comments": total,
        "meaningful": int(kpi["meaningful"] or 0),
        "positive": positive,
        "neutral": neutral,
        "negative": negative,
        "positive_rate": _pct(positive, total),
        "neutral_rate": _pct(neutral, total),
        "negative_rate": _pct(negative, total),
        "meaningful_rate": _pct(int(kpi["meaningful"] or 0), total),
        "likes": int(kpi["likes"] or 0),
        "avg_likes": round(int(kpi["likes"] or 0) / total, 2) if total else 0,
        "avg_sentiment": round(float(kpi["avg_sentiment"] or 0.5), 4),
        "regions": int(kpi["regions"] or 0),
        "first_date": kpi["first_date"],
        "last_date": kpi["last_date"],
    }
    sentiment = [
        {"key": key, "name": SENTIMENT_LABELS[key], "value": count, "rate": _pct(count, total)}
        for key, count in (("positive", positive), ("neutral", neutral), ("negative", negative))
    ]
    timeline_rows = connection.execute(
        f"""
        SELECT c.date,
               COUNT(*) AS total,
               SUM(CASE WHEN c.sentiment = 'positive' THEN 1 ELSE 0 END) AS positive,
               SUM(CASE WHEN c.sentiment = 'neutral' THEN 1 ELSE 0 END) AS neutral,
               SUM(CASE WHEN c.sentiment = 'negative' THEN 1 ELSE 0 END) AS negative
        {base_join} AND c.date IS NOT NULL
        GROUP BY c.date ORDER BY c.date ASC
        """,
        params,
    ).fetchall()
    timeline = [dict(row) for row in timeline_rows]
    region_rows = connection.execute(
        f"""
        SELECT COALESCE(NULLIF(c.ip_label, ''), '未知') AS region, COUNT(*) AS count,
               ROUND(AVG(c.sentiment_score), 4) AS avg_sentiment
        {base_join}
        GROUP BY region ORDER BY count DESC, region LIMIT 10
        """,
        params,
    ).fetchall()
    regions = [dict(row) for row in region_rows]
    hour_rows = connection.execute(
        f"""
        SELECT c.hour, COUNT(*) AS count
        {base_join} AND c.hour IS NOT NULL
        GROUP BY c.hour
        """,
        params,
    ).fetchall()
    hour_map = {int(row["hour"]): int(row["count"]) for row in hour_rows}
    hourly = [{"hour": hour, "count": hour_map.get(hour, 0)} for hour in range(24)]
    # 领域情绪温度用于“全样本对比”，不随 category/video 的局部筛选而变化。
    # 这样即使正在看单个视频，也能把它放回整个样本的领域坐标中理解。
    category_rows = connection.execute(
        """
        SELECT v.category, COUNT(*) AS count,
               ROUND(AVG(c.sentiment_score), 4) AS avg_sentiment,
               SUM(CASE WHEN c.sentiment = 'positive' THEN 1 ELSE 0 END) AS positive
        FROM comments c JOIN videos v ON c.video_id = v.video_id
        GROUP BY v.category ORDER BY count DESC
        """
    ).fetchall()
    categories = [
        {
            **dict(row),
            "positive_rate": _pct(int(row["positive"]), int(row["count"])),
        }
        for row in category_rows
    ]
    high_likes = [
        dict(row)
        for row in connection.execute(
            f"""
            SELECT c.cid, c.video_id, c.text_raw, c.sentiment, c.sentiment_score,
                   c.like_count, c.created_at, c.ip_label,
                   v.title AS video_title, v.author, v.category
            {base_join}
            ORDER BY c.like_count DESC, c.created_at DESC
            LIMIT 6
            """,
            params,
        ).fetchall()
    ]
    keyword_texts = [
        row["text_clean"]
        for row in connection.execute(
            f"SELECT c.text_clean {base_join} AND c.is_meaningful = 1",
            params,
        ).fetchall()
    ]
    keywords = [
        {"name": word, "value": weight}
        for word, weight in tfidf_keywords(keyword_texts, top_k=64)
    ]
    # 类别下拉与视频矩阵不受 category/video 过滤影响，方便切换视图。
    all_videos = _video_rows(connection)
    all_categories = sorted(
        {v["category"] for v in all_videos if v.get("category")},
        key=lambda c: (-sum(1 for v in all_videos if v["category"] == c), c),
    )
    return {
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "scope": {
            "category": args.get("category"),
            "video_id": args.get("video_id"),
            "sentiment": args.get("sentiment"),
            "start": args.get("start"),
            "end": args.get("end"),
        },
        "kpis": kpis,
        "sentiment": sentiment,
        "timeline": timeline,
        "regions": regions,
        "hourly": hourly,
        "categories": categories,
        "category_options": all_categories,
        "keywords": keywords,
        "high_likes": high_likes,
        "videos": all_videos,
        "meta": _meta(connection),
    }


def create_app(db_path: str | Path = DB_PATH) -> Flask:
    app = Flask(__name__, static_folder=str(STATIC_DIR), static_url_path="/static")
    app.config["DB_PATH"] = str(db_path)
    app.config["JSON_AS_ASCII"] = False
    app.json.ensure_ascii = False

    def db_path_for_request() -> str:
        return app.config["DB_PATH"]

    def with_db():
        return closing(connect(db_path_for_request()))

    def require_db() -> None:
        if not Path(db_path_for_request()).exists():
            abort(503, description="数据库尚未构建，请先运行 scripts/build_database.py")

    @app.get("/")
    def index():
        return send_from_directory(app.static_folder, "index.html")

    @app.get("/api/health")
    def health():
        return jsonify({"ok": True, "db": db_path_for_request(), "exists": Path(db_path_for_request()).exists()})

    @app.get("/api/meta")
    def meta_api():
        require_db()
        with with_db() as conn:
            return jsonify(_meta(conn))

    @app.get("/api/videos")
    def videos_api():
        require_db()
        with with_db() as conn:
            return jsonify({"videos": _video_rows(conn), "meta": _meta(conn)})

    @app.get("/api/dashboard")
    def dashboard_api():
        require_db()
        args = {key: _clean_filter(request.args.get(key)) for key in FILTER_KEYS}
        db_file = db_path_for_request()
        try:
            version = os.stat(db_file).st_mtime_ns
        except OSError:
            version = 0
        cache_key = (db_file, version, tuple((key, args.get(key)) for key in FILTER_KEYS))
        with _DASHBOARD_CACHE_LOCK:
            cached = _DASHBOARD_CACHE.get(cache_key)
            if cached is not None:
                _DASHBOARD_CACHE.move_to_end(cache_key)
                response = jsonify(cached)
                response.headers["X-Cache"] = "HIT"
                return response
        with with_db() as conn:
            payload = dashboard_payload(conn, args)
        with _DASHBOARD_CACHE_LOCK:
            _DASHBOARD_CACHE[cache_key] = payload
            _DASHBOARD_CACHE.move_to_end(cache_key)
            while len(_DASHBOARD_CACHE) > _DASHBOARD_CACHE_LIMIT:
                _DASHBOARD_CACHE.popitem(last=False)
        response = jsonify(payload)
        response.headers["X-Cache"] = "MISS"
        return response

    @app.get("/api/comments")
    def comments_api():
        require_db()
        args = {key: _clean_filter(request.args.get(key)) for key in FILTER_KEYS}
        q = (request.args.get("q") or "").strip()
        sort = request.args.get("sort", "latest")
        try:
            page = max(1, int(request.args.get("page", "1")))
            page_size = min(100, max(1, int(request.args.get("page_size", "20"))))
        except ValueError:
            page, page_size = 1, 20
        where, params = _where(
            category=args.get("category"),
            video_id=args.get("video_id"),
            sentiment=args.get("sentiment"),
            start=args.get("start"),
            end=args.get("end"),
            q=q,
        )
        order_by = {
            "latest": "c.created_at DESC, c.like_count DESC",
            "likes": "c.like_count DESC, c.created_at DESC",
            "oldest": "c.created_at ASC, c.like_count DESC",
        }.get(sort, "c.created_at DESC, c.like_count DESC")
        base = "FROM comments c JOIN videos v ON c.video_id = v.video_id WHERE " + where
        with with_db() as conn:
            total = conn.execute(f"SELECT COUNT(*) AS n {base}", params).fetchone()["n"]
            rows = conn.execute(
                f"""
                SELECT c.cid, c.video_id, v.title AS video_title, v.author, v.category,
                       c.text_raw, c.text_clean, c.is_meaningful, c.like_count, c.reply_count,
                       c.ip_label, c.created_at, c.date, c.sentiment, c.sentiment_score,
                       c.hour, c.weekday
                {base}
                ORDER BY {order_by}
                LIMIT ? OFFSET ?
                """,
                params + [page_size, (page - 1) * page_size],
            ).fetchall()
            items = [dict(row) for row in rows]
        return jsonify(
            {
                "items": items,
                "total": total,
                "page": page,
                "page_size": page_size,
                "pages": (total + page_size - 1) // page_size if total else 0,
                "filters": {**args, "q": q, "sort": sort},
            }
        )

    @app.get("/api/insights")
    def insights_api():
        require_db()
        category = _clean_filter(request.args.get("category"))
        video_id = _clean_filter(request.args.get("video_id"))
        with with_db() as conn:
            scope = resolve_scope(conn, category=category, video_id=video_id)
            insight = load_insight(conn, scope)
            if insight is None:
                return jsonify({"error": "尚无 AI 洞察缓存，请先运行 scripts/seed_ai_insights.py"}), 404
            return jsonify(insight)

    @app.post("/api/insights/generate")
    def insights_generate_api():
        require_db()
        body = request.get_json(silent=True) or {}
        category = _clean_filter(body.get("category"))
        video_id = _clean_filter(body.get("video_id"))
        scope = scope_from_filters(category=category, video_id=video_id)
        with with_db() as conn:
            try:
                return jsonify(generate_insight(conn, scope))
            except AIUnavailable as exc:
                fallback = None
                try:
                    resolved = resolve_scope(conn, category=category, video_id=video_id)
                    fallback = load_insight(conn, resolved)
                except Exception:
                    fallback = None
                if fallback:
                    fallback["notice"] = f"{exc}；返回已缓存的预生成洞察。"
                    return jsonify(fallback)
                return jsonify({"error": str(exc)}), 503

    @app.errorhandler(404)
    def not_found(err):
        if request.path.startswith("/api/"):
            return jsonify({"error": getattr(err, "description", "not found")}), 404
        return err

    @app.errorhandler(503)
    def unavailable(err):
        if request.path.startswith("/api/"):
            return jsonify({"error": getattr(err, "description", "service unavailable")}), 503
        return err

    return app


app = create_app()


if __name__ == "__main__":
    host = os.getenv("HOST", "127.0.0.1")
    port = int(os.getenv("PORT", "5000"))
    app.run(host=host, port=port, debug=False, use_reloader=False)
