#!/usr/bin/env python
"""抖音视频评论数据分析可视化系统 —— Flask Web 应用。

页面：/（静态 Vue 3 + ECharts 看板）
API：/api/dashboard、/api/videos、/api/comments、/api/insights 等
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import sqlite3
import subprocess
import threading
import time
import webbrowser
from collections import OrderedDict
from contextlib import closing
from datetime import datetime
from ipaddress import ip_address
from pathlib import Path
from typing import Any

from flask import Flask, abort, jsonify, request, send_from_directory

from douyin_insight.ai import (
    AIUnavailable,
    ai_config,
    ai_is_configured,
    call_llm,
    generate_insight,
    load_insight,
    resolve_scope,
    scope_from_filters,
)
from douyin_insight.ai_settings import (
    AISettingsError,
    ai_settings_status,
    clear_ai_settings,
    save_ai_settings,
)
from douyin_insight.auth import AuthError, AuthStateError, DouyinAuthManager
from douyin_insight.config import DB_PATH, STATIC_DIR, TASK_DIR
from douyin_insight.database import connect
from douyin_insight.task_ai import generate_task_insight, task_ai_scope
from douyin_insight.tasks import (
    TaskManager,
    TaskNotFound,
    TaskStateError,
    TaskValidationError,
)
from douyin_insight.text_clean import is_meaningful
from douyin_insight.topics import tfidf_keywords

FILTER_KEYS = ("category", "video_id", "sentiment", "start", "end")
LIKE_FILTER_KEYS = ("min_likes", "top_per_video")
SENTIMENT_LABELS = {"positive": "正向", "neutral": "中性", "negative": "负向"}
_DASHBOARD_CACHE: "OrderedDict[tuple, dict[str, Any]]" = OrderedDict()
_DASHBOARD_CACHE_LOCK = threading.Lock()
_DASHBOARD_CACHE_LIMIT = 64


def _is_loopback_address(value: str | None) -> bool:
    address = str(value or "").strip()
    if address.lower().startswith("::ffff:"):
        address = address[7:]
    try:
        return ip_address(address).is_loopback
    except ValueError:
        return False


def _dashboard_browser_address(host: str, port: int) -> tuple[str, str]:
    """Return a browser URL and the address to probe for the local server."""
    bind_host = (host or "127.0.0.1").strip()
    if bind_host in {"0.0.0.0", ""}:
        connect_host = "127.0.0.1"
    elif bind_host in {"::", "[::]"}:
        connect_host = "::1"
    else:
        connect_host = bind_host
    display_host = f"[{connect_host}]" if ":" in connect_host and not connect_host.startswith("[") else connect_host
    return f"http://{display_host}:{int(port)}/", connect_host


def _edge_executable() -> str | None:
    """Locate the installed Microsoft Edge executable for app-window mode."""
    candidates: list[str] = []
    configured = os.getenv("DOU_PULSE_EDGE_PATH", "").strip()
    if configured:
        candidates.append(configured)
    on_path = shutil.which("msedge") or shutil.which("microsoft-edge")
    if on_path:
        candidates.append(on_path)
    for env_name in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA"):
        base = os.environ.get(env_name)
        if base:
            candidates.append(str(Path(base) / "Microsoft" / "Edge" / "Application" / "msedge.exe"))
    for candidate in candidates:
        try:
            if candidate and Path(candidate).is_file():
                return candidate
        except OSError:
            continue
    return None


def _launch_dashboard_window(url: str) -> bool:
    """Open the dashboard as an Edge app window, falling back to a browser tab."""
    edge = _edge_executable()
    if edge:
        try:
            subprocess.Popen(
                [edge, f"--app={url}", "--no-first-run"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
            )
            return True
        except OSError:
            pass
    try:
        return bool(webbrowser.open(url))
    except Exception:  # noqa: BLE001 - a missing browser must not stop the server
        return False


def _open_dashboard_when_ready(host: str, port: int, wait_seconds: float = 20.0) -> bool:
    """Open the local dashboard as an app-like window once the server is ready.

    This is enabled by start_dashboard.cmd (not by normal imports) so tests and
    scripted runs never open a window unexpectedly.
    """
    url, connect_host = _dashboard_browser_address(host, port)
    deadline = time.monotonic() + max(1.0, float(wait_seconds))
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((connect_host, int(port)), timeout=0.4):
                break
        except OSError:
            time.sleep(0.25)
    else:
        return False
    return _launch_dashboard_window(url)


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


def _comment_scope_clauses(
    *,
    min_likes: int | None = None,
    top_per_video: int | None = None,
    alias: str = "c",
) -> tuple[list[str], list[Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if min_likes is not None:
        clauses.append(f"{alias}.like_count >= ?")
        params.append(int(min_likes))
    if top_per_video:
        clauses.append(
            f"""{alias}.cid IN (
                SELECT cid FROM (
                    SELECT cid, ROW_NUMBER() OVER (
                        PARTITION BY video_id
                        ORDER BY like_count DESC, created_at DESC, cid DESC
                    ) AS rn
                    FROM comments
                ) WHERE rn <= ?
            )"""
        )
        params.append(int(top_per_video))
    return clauses, params


def _where(
    *,
    category: str | None = None,
    video_id: str | None = None,
    sentiment: str | None = None,
    start: str | None = None,
    end: str | None = None,
    q: str | None = None,
    min_likes: int | None = None,
    top_per_video: int | None = None,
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
    extra, extra_params = _comment_scope_clauses(
        min_likes=min_likes, top_per_video=top_per_video
    )
    clauses.extend(extra)
    params.extend(extra_params)
    return " AND ".join(clauses), params


def _pct(part: int, total: int) -> float:
    return round(part / total * 100, 1) if total else 0.0


def _video_rows(
    connection: sqlite3.Connection,
    *,
    min_likes: int | None = None,
    top_per_video: int | None = None,
) -> list[dict[str, Any]]:
    extra_clauses, extra_params = _comment_scope_clauses(
        min_likes=min_likes, top_per_video=top_per_video, alias="c"
    )
    join_extra = (" AND " + " AND ".join(extra_clauses)) if extra_clauses else ""
    rows = connection.execute(
        f"""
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
            {join_extra}
        GROUP BY v.video_id
        ORDER BY sample_count DESC, v.like_count DESC, v.video_id
        """,
        extra_params,
    ).fetchall()
    videos: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        item["hashtags"] = json.loads(item.pop("hashtags_json") or "[]")
        if item.get("cover_file"):
            item["cover"] = f"/static/{item['cover_file']}"
        elif item.get("cover_url"):
            item["cover"] = item["cover_url"]
        else:
            item["cover"] = None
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
        min_likes=args.get("min_likes"),
        top_per_video=args.get("top_per_video"),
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
    all_videos = _video_rows(
        connection,
        min_likes=args.get("min_likes"),
        top_per_video=args.get("top_per_video"),
    )
    all_categories = sorted(
        {v["category"] for v in all_videos if v.get("category")},
        key=lambda c: (-sum(1 for v in all_videos if v["category"] == c), c),
    )
    return {
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "scope": {
            "task_id": args.get("task_id"),
            "category": args.get("category"),
            "video_id": args.get("video_id"),
            "sentiment": args.get("sentiment"),
            "start": args.get("start"),
            "end": args.get("end"),
            "min_likes": args.get("min_likes"),
            "top_per_video": args.get("top_per_video"),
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


def create_app(
    db_path: str | Path = DB_PATH,
    task_dir: str | Path | None = None,
    auth_manager=None,
) -> Flask:
    app = Flask(__name__, static_folder=str(STATIC_DIR), static_url_path="/static")
    app.config["DB_PATH"] = str(db_path)
    app.config["TASK_DIR"] = str(task_dir or TASK_DIR)
    app.config["JSON_AS_ASCII"] = False
    app.json.ensure_ascii = False
    if auth_manager is None:
        auth_manager = DouyinAuthManager()
    task_manager = TaskManager(
        baseline_db_path=Path(app.config["DB_PATH"]),
        task_dir=Path(app.config["TASK_DIR"]),
        auth_manager=auth_manager,
    )
    app.extensions["task_manager"] = task_manager
    app.extensions["auth_manager"] = auth_manager

    def db_path_for_request() -> str:
        return app.config["DB_PATH"]

    def with_db():
        return closing(connect(db_path_for_request()))

    def require_db() -> None:
        if not Path(db_path_for_request()).exists():
            abort(503, description="数据库尚未构建，请先运行 scripts/build_database.py")

    def task_id_from(source) -> str | None:
        raw = source.get("task_id") if source is not None else None
        if raw is None:
            return None
        value = str(raw).strip()
        return value or None

    def like_filters(source, task_id: str | None) -> tuple[int | None, int | None]:
        default_min, default_top = None, None
        if task_id:
            options = task_manager.task_options(task_id)
            default_min = options.get("min_likes")
            default_top = options.get("top_per_video")

        def parse(name: str, default: int | None, maximum: int) -> int | None:
            if name not in source:
                return default
            raw = source.get(name)
            if raw is None:
                return None
            if isinstance(raw, str):
                value = raw.strip()
                if not value or value.lower() in {"all", "none", "不限"}:
                    return None
                raw = value
            try:
                number = int(raw)
            except (TypeError, ValueError) as exc:
                raise TaskValidationError(f"{name} 必须是整数") from exc
            if number == 0:
                return None
            if number < 0 or number > maximum:
                raise TaskValidationError(f"{name} 必须在 0–{maximum} 之间")
            return number

        return parse("min_likes", default_min, 10_000_000), parse("top_per_video", default_top, 200)

    def auth_payload():
        response = jsonify({"auth": auth_manager.status()})
        response.headers["Cache-Control"] = "no-store"
        return response

    def ai_payload():
        response = jsonify({"ai": ai_settings_status()})
        response.headers["Cache-Control"] = "no-store"
        return response

    # ------------------------------------------------------------ local guard
    @app.before_request
    def local_management_guard():
        path = request.path.rstrip("/") or "/"
        managed = (
            path == "/collect"
            or path == "/api/insights/generate"
            or path.startswith("/api/auth")
            or path.startswith("/api/ai/config")
            or path.startswith("/api/tasks")
        )
        if managed and not _is_loopback_address(request.remote_addr):
            return jsonify({"error": "采集任务、登录与 AI 管理仅允许在本机访问。"}), 403
        if (
            request.method != "GET"
            and (path.startswith("/api/auth/") or path.startswith("/api/ai/config"))
            and request.headers.get("X-DOU-PULSE-LOCAL") != "1"
        ):
            return jsonify({"error": "登录与 AI 管理请求必须由本机采集页面发起。"}), 403
        return None

    # ------------------------------------------------------------------ pages
    @app.get("/")
    @app.get("/index.html")
    def index():
        return send_from_directory(app.static_folder, "index.html")

    @app.get("/collect")
    @app.get("/collect/")
    def collect_page():
        return send_from_directory(str(Path(app.static_folder) / "collect"), "index.html")

    @app.get("/api/health")
    def health():
        return jsonify(
            {
                "ok": True,
                "db": db_path_for_request(),
                "exists": Path(db_path_for_request()).exists(),
                "mode": "local",
                "custom_tasks": True,
                "login_mode": True,
                "ai_ui_config": True,
            }
        )

    # ------------------------------------------------------------- AI config
    @app.get("/api/ai/config")
    def ai_config_get_api():
        return ai_payload()

    @app.post("/api/ai/config")
    def ai_config_save_api():
        payload = request.get_json(silent=True)
        save_ai_settings(payload)
        return ai_payload()

    @app.post("/api/ai/config/clear")
    def ai_config_clear_api():
        clear_ai_settings()
        return ai_payload()

    @app.post("/api/ai/config/test")
    def ai_config_test_api():
        if not ai_is_configured():
            raise AISettingsError(
                "尚未配置在线 AI，请先填写并保存 API Base、API Key 和模型。"
            )
        config = ai_config()
        try:
            reply = call_llm(
                "你是一个 API 连接测试助手。请严格按用户要求回复，不要补充其他内容。",
                "请只回复两个字母：OK",
            )
        except AIUnavailable as exc:
            raise AISettingsError(f"AI 连接测试失败：{exc}") from exc
        response = jsonify(
            {
                "ok": True,
                "model": config.get("model") or "",
                "reply": str(reply or "")[:200],
                "message": "连接成功，在线模型已经响应。",
            }
        )
        response.headers["Cache-Control"] = "no-store"
        return response

    # ---------------------------------------------------------- local login
    @app.get("/api/auth/status")
    def auth_status_api():
        return auth_payload()

    @app.post("/api/auth/login")
    def auth_login_api():
        auth_manager.start_login()
        return auth_payload()

    @app.post("/api/auth/cancel")
    def auth_cancel_api():
        auth_manager.cancel_login()
        return auth_payload()

    @app.post("/api/auth/logout")
    def auth_logout_api():
        if task_manager.has_unfinished_authenticated_tasks():
            raise AuthStateError(
                "仍有使用本机登录态的任务处于待确认或运行状态，请先完成或取消这些任务，再退出并清理。"
            )
        auth_manager.logout()
        return auth_payload()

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

    # ------------------------------------------------------------------ tasks
    @app.get("/api/tasks")
    def tasks_api():
        limit = request.args.get("limit", "20")
        try:
            limit_int = int(limit)
        except ValueError:
            limit_int = 20
        return jsonify({"tasks": task_manager.list_tasks(limit_int)})

    @app.post("/api/tasks")
    def tasks_create_api():
        payload = request.get_json(silent=True)
        if payload is None:
            raise TaskValidationError("请求体必须是 JSON")
        task = task_manager.create_task(payload)
        return jsonify({"task": task}), 201

    @app.get("/api/tasks/<task_id>")
    def task_detail_api(task_id: str):
        return jsonify({"task": task_manager.get_task(task_id)})

    @app.post("/api/tasks/<task_id>/start")
    def task_start_api(task_id: str):
        payload = request.get_json(silent=True) or {}
        task = task_manager.start_selected(task_id, payload.get("video_ids"))
        return jsonify({"task": task})

    @app.post("/api/tasks/<task_id>/cancel")
    def task_cancel_api(task_id: str):
        return jsonify({"task": task_manager.cancel_task(task_id)})

    # ------------------------------------------------------------------ data
    @app.get("/api/dashboard")
    def dashboard_api():
        task_id = task_id_from(request.args)
        if task_id:
            db_file = str(task_manager.completed_db_path(task_id))
        else:
            require_db()
            db_file = db_path_for_request()
        args = {key: _clean_filter(request.args.get(key)) for key in FILTER_KEYS}
        min_likes, top_per_video = like_filters(request.args, task_id)
        args["min_likes"] = min_likes
        args["top_per_video"] = top_per_video
        args["task_id"] = task_id
        try:
            version = os.stat(db_file).st_mtime_ns
        except OSError:
            version = 0
        cache_key = (
            db_file,
            version,
            task_id,
            tuple((key, args.get(key)) for key in FILTER_KEYS + LIKE_FILTER_KEYS),
        )
        with _DASHBOARD_CACHE_LOCK:
            cached = _DASHBOARD_CACHE.get(cache_key)
            if cached is not None:
                _DASHBOARD_CACHE.move_to_end(cache_key)
                response = jsonify(cached)
                response.headers["X-Cache"] = "HIT"
                return response
        with closing(connect(db_file)) as conn:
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
        task_id = task_id_from(request.args)
        if task_id:
            db_file = str(task_manager.completed_db_path(task_id))
        else:
            require_db()
            db_file = db_path_for_request()
        args = {key: _clean_filter(request.args.get(key)) for key in FILTER_KEYS}
        min_likes, top_per_video = like_filters(request.args, task_id)
        args["min_likes"] = min_likes
        args["top_per_video"] = top_per_video
        args["task_id"] = task_id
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
            min_likes=min_likes,
            top_per_video=top_per_video,
        )
        order_by = {
            "latest": "c.created_at DESC, c.like_count DESC",
            "likes": "c.like_count DESC, c.created_at DESC",
            "oldest": "c.created_at ASC, c.like_count DESC",
        }.get(sort, "c.created_at DESC, c.like_count DESC")
        base = "FROM comments c JOIN videos v ON c.video_id = v.video_id WHERE " + where
        with closing(connect(db_file)) as conn:
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(comments)")}
            reply_select = "c.is_reply" if "is_reply" in columns else "0 AS is_reply"
            parent_select = "c.parent_cid" if "parent_cid" in columns else "NULL AS parent_cid"
            total = conn.execute(f"SELECT COUNT(*) AS n {base}", params).fetchone()["n"]
            rows = conn.execute(
                f"""
                SELECT c.cid, c.video_id, v.title AS video_title, v.author, v.category,
                       c.text_raw, c.text_clean, c.is_meaningful, c.like_count, c.reply_count,
                       c.ip_label, c.created_at, c.date, c.sentiment, c.sentiment_score,
                       c.hour, c.weekday, {reply_select}, {parent_select}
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

    # ------------------------------------------------------------------ insights
    @app.get("/api/insights")
    def insights_api():
        require_db()
        task_id = task_id_from(request.args)
        if task_id:
            completed_path = task_manager.completed_db_path(task_id)
            task = task_manager.get_task(task_id, include_candidates=False)
            min_likes, top_per_video = like_filters(request.args, task_id)
            scope = task_ai_scope(min_likes, top_per_video)
            with closing(connect(completed_path)) as conn:
                insight = load_insight(conn, scope)
                if insight is None:
                    insight = generate_task_insight(
                        conn,
                        label=task["title"],
                        min_likes=min_likes,
                        top_per_video=top_per_video,
                        allow_online=False,
                    )
                notice = (insight.get("payload") or {}).get("notice")
                if notice:
                    insight["notice"] = notice
                return jsonify(insight)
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
        if not request.is_json:
            return jsonify({"error": "请求体必须是 JSON。"}), 415
        body = request.get_json(silent=True) or {}
        task_id = task_id_from(body)
        if task_id:
            completed_path = task_manager.completed_db_path(task_id)
            task = task_manager.get_task(task_id, include_candidates=False)
            min_likes, top_per_video = like_filters(body, task_id)
            with closing(connect(completed_path)) as conn:
                insight = generate_task_insight(
                    conn,
                    label=task["title"],
                    min_likes=min_likes,
                    top_per_video=top_per_video,
                    allow_online=True,
                    force_online=True,
                )
            notice = (insight.get("payload") or {}).get("notice")
            if notice:
                insight["notice"] = notice
            return jsonify(insight)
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

    # ------------------------------------------------------------------ errors
    @app.errorhandler(TaskNotFound)
    def task_not_found(err):
        return jsonify({"error": f"任务不存在：{err}"}), 404

    @app.errorhandler(TaskStateError)
    def task_state_error(err):
        return jsonify({"error": str(err)}), 409

    @app.errorhandler(TaskValidationError)
    def task_validation_error(err):
        return jsonify({"error": str(err)}), 400

    @app.errorhandler(AuthStateError)
    def auth_state_error(err):
        return jsonify({"error": str(err)}), 409

    @app.errorhandler(AuthError)
    def auth_error(err):
        return jsonify({"error": str(err)}), 400

    @app.errorhandler(AISettingsError)
    def ai_settings_error(err):
        return jsonify({"error": str(err)}), 400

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
    if os.getenv("DOU_PULSE_OPEN_WINDOW") == "1":
        threading.Thread(
            target=_open_dashboard_when_ready,
            args=(host, port),
            name="dou-pulse-open-browser",
            daemon=True,
        ).start()
    app.run(host=host, port=port, debug=False, use_reloader=False)
