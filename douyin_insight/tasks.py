"""Task index and background orchestration for custom local collection.

The index lives in ``data/tasks/index.sqlite3``; each completed task has its
own SQLite database under ``data/tasks/<task_id>.db``. Nothing in this module
stores browser cookies, account credentials, or user session data. When a task
explicitly selects the optional local login mode, the session file is read from
the dedicated directory outside the project and is never copied into a task.
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from . import collector
from .auth import LOGIN_REQUIRED_MESSAGE
from .config import (
    ANONYMOUS_COMMENT_LIMIT,
    LOGGED_IN_COMMENT_LIMIT_DEFAULT,
    LOGGED_IN_COMMENT_LIMIT_MAX,
    MAX_CANDIDATES,
    MAX_TASK_VIDEOS,
    RAW_RELATED_DIR,
    TASK_DIR,
)
from .database import connect
from .domain_pool import discover_domain_candidates
from .task_ai import generate_task_insight
from .task_analysis import build_task_database

INDEX_SCHEMA = """
CREATE TABLE IF NOT EXISTS collection_tasks (
    task_id TEXT PRIMARY KEY,
    mode TEXT NOT NULL,
    title TEXT,
    input TEXT,
    options_json TEXT,
    candidates_json TEXT,
    selected_ids_json TEXT,
    status TEXT NOT NULL,
    stage TEXT,
    progress_json TEXT,
    error TEXT,
    video_count INTEGER DEFAULT 0,
    comment_count INTEGER DEFAULT 0,
    db_path TEXT,
    created_at TEXT,
    started_at TEXT,
    finished_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_collection_tasks_created
    ON collection_tasks(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_collection_tasks_status
    ON collection_tasks(status);
"""

ACTIVE_STATUSES = ("queued", "discovering", "running", "cancelling")
FINISHED_STATUSES = ("completed", "failed", "cancelled")


class TaskValidationError(ValueError):
    """Bad user input for a task."""


class TaskNotFound(LookupError):
    """The requested task does not exist."""


class TaskStateError(RuntimeError):
    """The requested task is not in a state that permits the operation."""


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def _load_json(value: str | None, fallback: Any) -> Any:
    if not value:
        return fallback
    try:
        return json.loads(value)
    except (TypeError, json.JSONDecodeError):
        return fallback


def _safe_error(exc: Exception) -> str:
    text = str(exc).strip() or type(exc).__name__
    text = re.sub(r"https?://\S+", "[url]", text)
    return text[:300]


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value or "").strip().lower() in {"1", "true", "yes", "on", "是"}


def _optional_int(value: Any, name: str, *, minimum: int, maximum: int) -> int | None:
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise TaskValidationError(f"{name} 必须是整数") from exc
    if parsed < minimum or parsed > maximum:
        raise TaskValidationError(f"{name} 必须在 {minimum}–{maximum} 之间")
    return parsed


def normalize_options(raw: dict[str, Any] | None) -> dict[str, Any]:
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise TaskValidationError("options 必须是 JSON 对象")
    label = str(raw.get("label") or "").strip()
    if len(label) > 40:
        raise TaskValidationError("分组/领域标签不能超过 40 个字符")
    try:
        reply_limit = int(raw.get("reply_limit") or 30)
        candidate_limit = int(raw.get("candidate_limit") or 20)
    except (TypeError, ValueError) as exc:
        raise TaskValidationError("回复上限和候选数量上限必须是整数") from exc
    reply_limit = min(200, max(1, reply_limit))
    candidate_limit = min(MAX_CANDIDATES, max(1, candidate_limit))
    viewer_mode = str(raw.get("viewer_mode") or "anonymous").strip().lower()
    if viewer_mode not in {"anonymous", "authenticated"}:
        raise TaskValidationError("访问方式必须是 anonymous（匿名）或 authenticated（本机登录态）")
    if viewer_mode == "authenticated":
        max_comments = _optional_int(
            raw.get("max_comments"),
            "每视频一级评论上限",
            minimum=1,
            maximum=LOGGED_IN_COMMENT_LIMIT_MAX,
        )
        if max_comments is None:
            max_comments = LOGGED_IN_COMMENT_LIMIT_DEFAULT
    else:
        # The anonymous public view is fixed; never accept a requested higher
        # cap as if it had been applied.
        max_comments = ANONYMOUS_COMMENT_LIMIT
    options = {
        "label": label,
        "include_replies": _as_bool(raw.get("include_replies")),
        "reply_limit": reply_limit,
        "min_likes": _optional_int(raw.get("min_likes"), "最低点赞数", minimum=0, maximum=10_000_000),
        "top_per_video": _optional_int(raw.get("top_per_video"), "每视频 Top N", minimum=1, maximum=200),
        "author_sort": "latest" if str(raw.get("author_sort")) == "latest" else "likes",
        "candidate_limit": candidate_limit,
        "viewer_mode": viewer_mode,
        "max_comments": max_comments,
    }
    return options


class TaskManager:
    def __init__(
        self,
        *,
        baseline_db_path: str | Path,
        task_dir: str | Path = TASK_DIR,
        max_workers: int = 2,
        auth_manager=None,
    ):
        self.baseline_db_path = Path(baseline_db_path)
        self.task_dir = Path(task_dir)
        self.index_path = self.task_dir / "index.sqlite3"
        self.max_workers = max_workers
        self._lock = threading.RLock()
        self._initialized = False
        self._executor: ThreadPoolExecutor | None = None
        self._events: dict[str, threading.Event] = {}
        self.discover_fn = None  # test seam; same call shape as default
        self.collect_fn = collector.collect_videos
        self.build_fn = build_task_database
        self.insight_fn = generate_task_insight
        self.auth_manager = auth_manager
        self._authenticated_semaphore = threading.Semaphore(1)

    def _authenticated_session_path(self) -> Path:
        if self.auth_manager is None or not self.auth_manager.is_ready():
            raise TaskValidationError(LOGIN_REQUIRED_MESSAGE)
        session_path = self.auth_manager.session_path()
        if session_path is None:
            raise TaskValidationError(LOGIN_REQUIRED_MESSAGE)
        return Path(session_path)

    def has_unfinished_authenticated_tasks(self) -> bool:
        """Whether pending/running work still depends on the local session."""
        self.ensure_ready()
        connection = self._connect()
        try:
            rows = connection.execute(
                """
                SELECT options_json FROM collection_tasks
                WHERE status NOT IN ('completed', 'failed', 'cancelled')
                """
            ).fetchall()
        finally:
            connection.close()
        return any(
            _load_json(row["options_json"], {}).get("viewer_mode") == "authenticated"
            for row in rows
        )

    # ------------------------------------------------------------------ storage
    def _connect(self) -> sqlite3.Connection:
        self.task_dir.mkdir(parents=True, exist_ok=True)
        connection = connect(self.index_path)
        connection.executescript(INDEX_SCHEMA)
        return connection

    def ensure_ready(self) -> None:
        with self._lock:
            if self._initialized:
                return
            self.task_dir.mkdir(parents=True, exist_ok=True)
            connection = self._connect()
            # Any job active when the previous process stopped cannot be resumed
            # safely (there is no durable browser session).
            connection.execute(
                """
                UPDATE collection_tasks
                SET status = 'failed',
                    stage = '任务中断',
                    error = COALESCE(NULLIF(error, ''), '服务重启，任务中断，请重新发起'),
                    finished_at = COALESCE(finished_at, ?)
                WHERE status IN ('queued', 'discovering', 'running', 'cancelling')
                """,
                (_now(),),
            )
            connection.commit()
            connection.close()
            self._executor = ThreadPoolExecutor(max_workers=self.max_workers, thread_name_prefix="douyin-task")
            self._initialized = True

    def shutdown(self) -> None:
        with self._lock:
            if self._executor is not None:
                self._executor.shutdown(wait=False, cancel_futures=True)
                self._executor = None
            self._initialized = False

    def _get_row(self, task_id: str) -> dict[str, Any] | None:
        connection = self._connect()
        try:
            row = connection.execute("SELECT * FROM collection_tasks WHERE task_id = ?", (task_id,)).fetchone()
            return dict(row) if row else None
        finally:
            connection.close()

    def _update(self, task_id: str, **fields: Any) -> None:
        if not fields:
            return
        allowed = {
            "title", "options_json", "candidates_json", "selected_ids_json", "status",
            "stage", "progress_json", "error", "video_count", "comment_count", "db_path",
            "started_at", "finished_at",
        }
        selected = {key: value for key, value in fields.items() if key in allowed}
        if not selected:
            return
        columns = ", ".join(f"{key} = ?" for key in selected)
        with self._lock:
            connection = self._connect()
            try:
                connection.execute(
                    f"UPDATE collection_tasks SET {columns} WHERE task_id = ?",
                    [*selected.values(), task_id],
                )
                connection.commit()
            finally:
                connection.close()

    def _public_task(self, row: dict[str, Any], *, include_candidates: bool = True) -> dict[str, Any]:
        options = _load_json(row.get("options_json"), {})
        progress = _load_json(row.get("progress_json"), {})
        candidates = _load_json(row.get("candidates_json"), []) if include_candidates else []
        selected = _load_json(row.get("selected_ids_json"), [])
        url_params: list[tuple[str, str]] = [("task_id", row["task_id"])]
        if options.get("min_likes") is not None:
            url_params.append(("min_likes", str(options["min_likes"])))
        if options.get("top_per_video") is not None:
            url_params.append(("top_per_video", str(options["top_per_video"])))
        result = {
            "task_id": row["task_id"],
            "mode": row["mode"],
            "title": row.get("title") or "",
            "input": row.get("input") or "",
            "status": row["status"],
            "stage": row.get("stage") or "",
            "error": row.get("error"),
            "progress": progress,
            "options": options,
            "candidates": candidates if include_candidates else [],
            "selected_video_ids": selected,
            "video_count": int(row.get("video_count") or 0),
            "comment_count": int(row.get("comment_count") or 0),
            "created_at": row.get("created_at"),
            "started_at": row.get("started_at"),
            "finished_at": row.get("finished_at"),
        }
        if row.get("status") == "completed":
            result["dashboard_url"] = "/?" + urlencode(url_params)
        return result

    def get_task(self, task_id: str, *, include_candidates: bool = True) -> dict[str, Any]:
        self.ensure_ready()
        row = self._get_row(task_id)
        if not row:
            raise TaskNotFound(task_id)
        return self._public_task(row, include_candidates=include_candidates)

    def list_tasks(self, limit: int = 20) -> list[dict[str, Any]]:
        self.ensure_ready()
        limit = max(1, min(100, int(limit)))
        connection = self._connect()
        try:
            rows = connection.execute(
                "SELECT * FROM collection_tasks ORDER BY created_at DESC, task_id DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [self._public_task(dict(row), include_candidates=False) for row in rows]
        finally:
            connection.close()

    def completed_db_path(self, task_id: str) -> Path:
        self.ensure_ready()
        row = self._get_row(task_id)
        if not row:
            raise TaskNotFound(task_id)
        if row.get("status") != "completed":
            raise TaskStateError("采集任务尚未完成，暂时不能查看看板")
        path = Path(row.get("db_path") or "")
        if not path.is_file():
            raise TaskStateError("任务数据库不存在，请重新采集")
        return path

    def task_options(self, task_id: str) -> dict[str, Any]:
        self.ensure_ready()
        row = self._get_row(task_id)
        if not row:
            raise TaskNotFound(task_id)
        return _load_json(row.get("options_json"), {})

    # ------------------------------------------------------------------ create
    def _parse_task_input(
        self, mode: str, text: str, options: dict[str, Any]
    ) -> tuple[list[str], str]:
        selected_ids: list[str] = []
        try:
            if mode == "video":
                ids = collector.parse_video_ids(text)
                if len(ids) != 1:
                    raise TaskValidationError("单视频模式只能输入一个视频链接或 ID；多个视频请选择“视频列表”")
                selected_ids = ids
                title = f"单视频采集 · {ids[0]}"
                options["category_label"] = options.get("label") or "自定义视频"
            elif mode == "links":
                ids = collector.parse_video_ids(text)
                if len(ids) > MAX_TASK_VIDEOS:
                    raise TaskValidationError(f"一次最多采集 {MAX_TASK_VIDEOS} 个视频")
                selected_ids = ids
                title = f"批量视频 · {len(ids)} 个"
                options["category_label"] = options.get("label") or "批量视频"
            elif mode == "author":
                collector.parse_author_sec_uid(text)
                title = "博主系列 · 正在读取公开作品"
                options["category_label"] = options.get("label") or "博主系列"
            else:
                if len(text) > 40:
                    raise TaskValidationError("领域关键词不能超过 40 个字符")
                title = f"领域候选 · {text}"
                options["category_label"] = options.get("label") or text
        except TaskValidationError:
            raise
        except ValueError as exc:
            raise TaskValidationError(str(exc)) from exc
        return selected_ids, title

    def create_task(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise TaskValidationError("请求体必须是 JSON 对象")
        mode = str(payload.get("mode") or "").strip().lower()
        if mode not in {"video", "links", "author", "domain"}:
            raise TaskValidationError("mode 必须是 video / links / author / domain")
        text = str(payload.get("input") or "").strip()
        if not text:
            raise TaskValidationError("请输入视频链接、视频 ID、博主主页或领域关键词")
        options = normalize_options(payload.get("options") if "options" in payload else payload)

        selected_ids, title = self._parse_task_input(mode, text, options)
        if options["viewer_mode"] == "authenticated":
            self._authenticated_session_path()

        task_id = f"{datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
        initial_progress = (
            {"stage": "准备检索候选", "message": "等待后台检索公开候选视频", "current": 0, "total": 0}
            if mode in {"author", "domain"}
            else {"stage": "排队中", "message": "等待后台采集", "current": 0, "total": len(selected_ids)}
        )
        self.ensure_ready()
        connection = self._connect()
        try:
            connection.execute(
                """
                INSERT INTO collection_tasks (
                    task_id, mode, title, input, options_json, candidates_json,
                    selected_ids_json, status, stage, progress_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    task_id,
                    mode,
                    title,
                    text,
                    _json(options),
                    "[]",
                    _json(selected_ids),
                    "queued",
                    initial_progress["stage"],
                    _json(initial_progress),
                    _now(),
                ),
            )
            connection.commit()
        finally:
            connection.close()

        event = threading.Event()
        self._events[task_id] = event
        if mode in {"author", "domain"}:
            self._executor.submit(self._run_discovery, task_id, event)
        else:
            self._executor.submit(self._run_collection, task_id, selected_ids, event)
        return self.get_task(task_id)

    def start_selected(self, task_id: str, video_ids: Any) -> dict[str, Any]:
        self.ensure_ready()
        row = self._get_row(task_id)
        if not row:
            raise TaskNotFound(task_id)
        if row.get("status") != "candidate_ready":
            raise TaskStateError("当前任务没有待确认的候选视频")
        candidates = _load_json(row.get("candidates_json"), [])
        candidate_ids = {str(item.get("video_id")) for item in candidates}
        if not isinstance(video_ids, list):
            raise TaskValidationError("video_ids 必须是数组")
        selected: list[str] = []
        for value in video_ids:
            value = str(value)
            if value not in candidate_ids:
                raise TaskValidationError(f"视频不在候选列表中：{value[:40]}")
            if value not in selected:
                selected.append(value)
        if not selected:
            raise TaskValidationError("请至少选择一个候选视频")
        if len(selected) > MAX_TASK_VIDEOS:
            raise TaskValidationError(f"一次最多采集 {MAX_TASK_VIDEOS} 个视频")
        options = _load_json(row.get("options_json"), {})
        if options.get("viewer_mode") == "authenticated":
            self._authenticated_session_path()

        progress = _load_json(row.get("progress_json"), {})
        progress.update({"stage": "已确认候选", "message": f"已选择 {len(selected)} 个视频，等待采集", "current": 0, "total": len(selected)})
        self._update(
            task_id,
            selected_ids_json=_json(selected),
            status="queued",
            stage="已确认候选",
            progress_json=_json(progress),
            error=None,
        )
        event = threading.Event()
        self._events[task_id] = event
        self._executor.submit(self._run_collection, task_id, selected, event)
        return self.get_task(task_id)

    def cancel_task(self, task_id: str) -> dict[str, Any]:
        self.ensure_ready()
        row = self._get_row(task_id)
        if not row:
            raise TaskNotFound(task_id)
        status = row.get("status")
        if status in FINISHED_STATUSES:
            return self._public_task(row)
        if status == "candidate_ready":
            self._update(
                task_id,
                status="cancelled",
                stage="已取消",
                error="用户取消",
                finished_at=_now(),
            )
            return self.get_task(task_id)
        event = self._events.get(task_id)
        if event is None:
            event = threading.Event()
            self._events[task_id] = event
        event.set()
        progress = _load_json(row.get("progress_json"), {})
        progress.update({"stage": "正在取消", "message": "已收到取消请求，将在当前步骤完成后停止"})
        self._update(
            task_id,
            status="cancelling",
            stage="正在取消",
            progress_json=_json(progress),
        )
        return self.get_task(task_id)

    # ------------------------------------------------------------------ workers
    def _progress_callback(self, task_id: str):
        def callback(update: dict[str, Any]) -> None:
            with self._lock:
                row = self._get_row(task_id)
                if not row or row.get("status") not in {"discovering", "running"}:
                    return
                progress = _load_json(row.get("progress_json"), {})
                progress.update(update)
                self._update(
                    task_id,
                    stage=str(progress.get("stage") or row.get("stage") or ""),
                    progress_json=_json(progress),
                )

        return callback

    def _default_discover(self, mode: str, query: str, options: dict[str, Any], progress, cancel_event):
        if mode == "author":
            return collector.discover_author_candidates(
                query,
                options,
                progress=progress,
                cancel_event=cancel_event,
            )
        if mode == "domain":
            return discover_domain_candidates(
                query,
                options,
                baseline_db_path=self.baseline_db_path,
                related_dir=RAW_RELATED_DIR,
                progress=progress,
                cancel_event=cancel_event,
            )
        raise TaskValidationError(f"不支持的候选检索模式：{mode}")

    def _run_discovery(self, task_id: str, cancel_event: threading.Event) -> None:
        row = self._get_row(task_id)
        if not row:
            return
        try:
            if cancel_event.is_set():
                raise collector.Cancelled("任务已取消")
            options = _load_json(row.get("options_json"), {})
            self._update(
                task_id,
                status="discovering",
                stage="正在检索候选视频",
                started_at=row.get("started_at") or _now(),
                error=None,
            )
            progress = self._progress_callback(task_id)
            result = self.discover_fn(
                row["mode"],
                row["input"],
                options,
                progress,
                cancel_event,
            ) if self.discover_fn is not None else self._default_discover(
                row["mode"], row["input"], options, progress, cancel_event
            )
            collector.check_cancel(cancel_event)
            candidates: list[dict[str, Any]] = []
            seen: set[str] = set()
            for item in (result or {}).get("candidates") or []:
                video_id = str(item.get("video_id") or "")
                if video_id and video_id not in seen:
                    seen.add(video_id)
                    candidates.append({**item, "video_id": video_id})
                if len(candidates) >= MAX_CANDIDATES:
                    break
            if not candidates:
                raise TaskValidationError("没有检索到候选视频")
            if row["mode"] == "domain" and not options.get("label") and (result or {}).get("category_label"):
                options["category_label"] = result["category_label"]
            title = str((result or {}).get("title") or row.get("title") or "").strip()[:80]
            old_progress = _load_json(self._get_row(task_id).get("progress_json") if self._get_row(task_id) else "{}", {})
            candidate_progress = {
                **old_progress,
                "stage": "候选视频已就绪",
                "message": f"已找到 {len(candidates)} 个候选视频，请选择并确认",
                "current": len(candidates),
                "total": len(candidates),
                "candidate_source": (result or {}).get("source") or "",
                "warnings": list((result or {}).get("warnings") or []),
            }
            self._update(
                task_id,
                title=title,
                options_json=_json(options),
                candidates_json=_json(candidates),
                status="candidate_ready",
                stage="候选视频已就绪",
                progress_json=_json(candidate_progress),
                error=None,
            )
        except collector.Cancelled:
            self._finish_cancelled(task_id)
        except Exception as exc:  # noqa: BLE001
            self._finish_failed(task_id, exc)
        finally:
            self._events.pop(task_id, None)

    def _run_collection(self, task_id: str, video_ids: list[str], cancel_event: threading.Event) -> None:
        row = self._get_row(task_id)
        if not row:
            return
        try:
            if cancel_event.is_set():
                raise collector.Cancelled("任务已取消")
            options = _load_json(row.get("options_json"), {})
            selected = [str(v) for v in (video_ids or [])]
            if not selected:
                raise TaskValidationError("没有选择需要采集的视频")
            self._update(
                task_id,
                status="running",
                stage="正在采集视频评论",
                started_at=row.get("started_at") or _now(),
                finished_at=None,
                error=None,
            )
            progress = self._progress_callback(task_id)
            if options.get("viewer_mode") == "authenticated":
                # One authenticated task at a time keeps browser access slow
                # and predictable; anonymous tasks are unaffected.
                acquired = False
                try:
                    acquired = self._authenticated_semaphore.acquire(blocking=False)
                    if not acquired:
                        progress({
                            "stage": "等待登录态任务",
                            "message": "本机登录态任务按顺序执行，正在等待前一个任务完成。",
                        })
                        while not acquired:
                            collector.check_cancel(cancel_event)
                            acquired = self._authenticated_semaphore.acquire(timeout=0.25)
                    collector.check_cancel(cancel_event)
                    session_path = self._authenticated_session_path()
                    try:
                        result = self.collect_fn(
                            selected,
                            options,
                            progress=progress,
                            cancel_event=cancel_event,
                            storage_state=str(session_path),
                        )
                    except collector.LoginRequired:
                        if self.auth_manager is not None:
                            self.auth_manager.invalidate_session(
                                "任务未通过本机登录态检查，已停止并忘记失效会话；请重新扫码登录后再创建任务。"
                            )
                        raise
                finally:
                    if acquired:
                        self._authenticated_semaphore.release()
            else:
                result = self.collect_fn(
                    selected,
                    options,
                    progress=progress,
                    cancel_event=cancel_event,
                )
            collector.check_cancel(cancel_event)
            records = result.get("records") or []
            errors = result.get("errors") or []
            if not records:
                detail = errors[0].get("error") if errors else "没有成功采集到任何视频"
                raise collector.CollectionError(f"全部视频采集失败：{detail}")

            final_title = row.get("title") or ""
            if row.get("mode") == "video" and records[0].get("title"):
                final_title = f"单视频 · {str(records[0]['title'])[:50]}"
            raw_path = self.task_dir / f"{task_id}.raw.json"
            raw_path.write_text(_json(records), encoding="utf-8")

            db_path = self.task_dir / f"{task_id}.db"
            summary = self.build_fn(
                records,
                options,
                task_id=task_id,
                label=final_title,
                db_path=db_path,
            )
            collector.check_cancel(cancel_event)

            ai_warning = ""
            try:
                task_connection = connect(db_path)
                try:
                    self.insight_fn(
                        task_connection,
                        label=final_title,
                        min_likes=options.get("min_likes"),
                        top_per_video=options.get("top_per_video"),
                        allow_online=True,
                    )
                finally:
                    task_connection.close()
            except Exception as exc:  # noqa: BLE001 - insights should not fail a collection
                ai_warning = f"AI 摘要暂不可用：{_safe_error(exc)}"
            collector.check_cancel(cancel_event)

            latest = self._get_row(task_id) or row
            previous = _load_json(latest.get("progress_json"), {})
            previous.update(
                {
                    "stage": "采集完成",
                    "message": f"已完成 {len(records)} 个视频，采集 {int(summary.get('comments') or 0)} 条评论",
                    "current": len(records),
                    "total": len(selected),
                    "videos_done": len(records),
                    "videos_failed": len(errors),
                    "comments_collected": int(summary.get("comments") or 0),
                    "top_level_comments": int(summary.get("top_level_comments") or 0),
                    "reply_comments": int(summary.get("reply_comments") or 0),
                    "errors": errors[-20:],
                    "summary": summary,
                    "ai_warning": ai_warning,
                }
            )
            self._update(
                task_id,
                status="completed",
                stage="采集完成",
                title=final_title[:80],
                options_json=_json(options),
                progress_json=_json(previous),
                error=None,
                video_count=len(records),
                comment_count=int(summary.get("comments") or 0),
                db_path=str(db_path),
                finished_at=_now(),
            )
        except collector.Cancelled:
            self._finish_cancelled(task_id)
        except Exception as exc:  # noqa: BLE001
            self._finish_failed(task_id, exc)
        finally:
            self._events.pop(task_id, None)

    def _finish_failed(self, task_id: str, exc: Exception) -> None:
        row = self._get_row(task_id)
        if not row:
            return
        progress = _load_json(row.get("progress_json"), {})
        progress.update({"stage": "采集失败", "message": _safe_error(exc), "errors": progress.get("errors") or []})
        self._update(
            task_id,
            status="failed",
            stage="采集失败",
            progress_json=_json(progress),
            error=_safe_error(exc),
            finished_at=_now(),
        )

    def _finish_cancelled(self, task_id: str) -> None:
        row = self._get_row(task_id)
        if not row:
            return
        progress = _load_json(row.get("progress_json"), {})
        progress.update({"stage": "已取消", "message": "任务已取消"})
        self._update(
            task_id,
            status="cancelled",
            stage="已取消",
            progress_json=_json(progress),
            finished_at=_now(),
        )
