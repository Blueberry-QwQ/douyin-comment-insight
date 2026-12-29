"""AI 洞察模块。

缓存优先、在线模型可选：
- 演示环境未配置大模型密钥时，返回由 DSH 模型离线生成并缓存的洞察；
- 配置 AI_API_BASE / AI_API_KEY / AI_MODEL 后，可在页面上点击“重新解读”，
  由后端调用 OpenAI 兼容的 /chat/completions 接口重新生成。
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from collections import Counter
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import requests

from .config import DB_PATH
from .database import connect
from .text_clean import is_meaningful
from .topics import tfidf_keywords

SHANGHAI = ZoneInfo("Asia/Shanghai")


class AIUnavailable(RuntimeError):
    """在线模型未配置或调用失败。"""


def now_iso() -> str:
    return datetime.now(SHANGHAI).isoformat(timespec="seconds")


def ai_config() -> dict[str, str]:
    return {
        "base": os.getenv("AI_API_BASE", "").strip(),
        "key": os.getenv("AI_API_KEY", "").strip(),
        "model": os.getenv("AI_MODEL", "").strip(),
    }


def ai_is_configured() -> bool:
    cfg = ai_config()
    return bool(cfg["base"] and cfg["key"] and cfg["model"])


def scope_from_filters(category: str | None = None, video_id: str | None = None) -> str:
    if video_id:
        return f"video:{video_id}"
    if category and category not in {"all", "全部"}:
        return f"category:{category}"
    return "all"


def scope_label(connection: sqlite3.Connection, scope: str) -> str:
    if scope == "all":
        return "全部样本视频"
    if scope.startswith("category:"):
        return f"内容领域 · {scope.split(':', 1)[1]}"
    if scope.startswith("video:"):
        row = connection.execute(
            "SELECT title FROM videos WHERE video_id = ?", (scope.split(":", 1)[1],)
        ).fetchone()
        return row["title"] if row and row["title"] else scope.split(":", 1)[1]
    return scope


def resolve_scope(
    connection: sqlite3.Connection,
    category: str | None = None,
    video_id: str | None = None,
) -> str:
    """只在有精确缓存时使用精确 scope；视频没有专属缓存时退到类别/全局。"""
    candidates: list[str] = []
    if video_id:
        candidates.append(f"video:{video_id}")
        row = connection.execute(
            "SELECT category FROM videos WHERE video_id = ?", (video_id,)
        ).fetchone()
        if row and row["category"]:
            candidates.append(f"category:{row['category']}")
    elif category and category not in {"all", "全部"}:
        candidates.append(f"category:{category}")
    candidates.append("all")
    for candidate in candidates:
        exists = connection.execute(
            "SELECT 1 FROM ai_insights WHERE scope = ?", (candidate,)
        ).fetchone()
        if exists:
            return candidate
    return "all"


def load_insight(connection: sqlite3.Connection, scope: str) -> dict[str, Any] | None:
    row = connection.execute(
        "SELECT * FROM ai_insights WHERE scope = ?", (scope,)
    ).fetchone()
    if not row:
        return None
    return {
        "scope": row["scope"],
        "scope_label": row["scope_label"],
        "model": row["model"],
        "generated_at": row["generated_at"],
        "source": row["source"],
        "payload": json.loads(row["payload_json"]),
    }


def _scope_stats(connection: sqlite3.Connection, scope: str) -> tuple[dict[str, Any], list[dict[str, Any]], list[str]]:
    params: list[Any] = []
    if scope.startswith("category:"):
        where = "WHERE v.category = ?"
        params.append(scope.split(":", 1)[1])
    elif scope.startswith("video:"):
        where = "WHERE c.video_id = ?"
        params.append(scope.split(":", 1)[1])
    else:
        where = ""
    rows = connection.execute(
        f"""
        SELECT c.cid, c.video_id, v.title AS video_title, v.category, c.text_raw,
               c.text_clean, c.is_meaningful, c.sentiment, c.sentiment_score,
               c.like_count, c.reply_count, c.created_at, c.ip_label, c.hour
        FROM comments c JOIN videos v ON c.video_id = v.video_id
        {where}
        """,
        params,
    ).fetchall()
    comments = [dict(row) for row in rows]
    n = len(comments)
    sentiment = {key: sum(1 for c in comments if c["sentiment"] == key) for key in ("positive", "neutral", "negative")}
    stats: dict[str, Any] = {
        "sample_videos": len({c["video_id"] for c in comments}),
        "sample_comments": n,
        "meaningful_texts": sum(1 for c in comments if c["is_meaningful"]),
        "sentiment_counts": sentiment,
        "positive_rate": round(sentiment["positive"] / n * 100, 1) if n else 0.0,
        "neutral_rate": round(sentiment["neutral"] / n * 100, 1) if n else 0.0,
        "negative_rate": round(sentiment["negative"] / n * 100, 1) if n else 0.0,
        "top_categories": [
            {"category": category, "count": count}
            for category, count in sorted(
                Counter(c["category"] for c in comments).items(),
                key=lambda item: (-item[1], item[0]),
            )[:8]
        ],
        "hourly_counts": [
            {"hour": hour, "count": count}
            for hour, count in sorted(Counter(c["hour"] for c in comments if c["hour"] is not None).items())
        ],
        "keyword_candidates": [
            {"word": w, "weight": round(s, 4)}
            for w, s in tfidf_keywords([c["text_clean"] for c in comments if c["is_meaningful"]], top_k=18)
        ],
        "data_caveat": "这是未登录状态下公开可见的有限评论样本，不代表平台全量评论。",
    }
    # 选样：高赞 + 各情感/主题尽量覆盖 + 最新评论，固定排序，结果可复现。
    chosen: list[dict[str, Any]] = []
    seen: set[str] = set()
    for comment in sorted(comments, key=lambda c: (-c["like_count"], c["created_at"] or ""))[:12]:
        if comment["cid"] not in seen:
            chosen.append(comment); seen.add(comment["cid"])
    for sentiment_key in ("negative", "neutral"):
        for comment in [c for c in comments if c["sentiment"] == sentiment_key][:6]:
            if comment["cid"] not in seen:
                chosen.append(comment); seen.add(comment["cid"])
    for comment in sorted(comments, key=lambda c: c["created_at"] or "", reverse=True)[:12]:
        if comment["cid"] not in seen:
            chosen.append(comment); seen.add(comment["cid"])
    return stats, chosen[:36], [c["cid"] for c in comments]


def _prompt(stats: dict[str, Any], samples: list[dict[str, Any]], label: str) -> tuple[str, str]:
    system = (
        "你是一名短视频评论数据分析师。你的任务是基于给定统计数据与真实评论样本，"
        "总结用户关注点、情绪特征和可执行建议。必须区分“数据事实”和“解释推断”；"
        "不得编造样本中不存在的数字、主题或评论。只输出合法 JSON，不要 Markdown 代码围栏。"
    )
    sample_text = [
        {
            "cid": c["cid"],
            "video_id": c["video_id"],
            "video_title": c["video_title"],
            "text": c["text_raw"],
            "sentiment": c["sentiment"],
            "likes": c["like_count"],
            "created_at": c["created_at"],
        }
        for c in samples
    ]
    user = (
        f"分析范围：{label}\n\n【后端统计】\n{json.dumps(stats, ensure_ascii=False, indent=2)}\n\n"
        f"【评论样本】\n{json.dumps(sample_text, ensure_ascii=False, indent=2)}\n\n"
        "请输出如下 JSON 结构：\n"
        "{\n"
        '  "headline": "一句话结论，不超过28字",\n'
        '  "summary": "80-140字的整体解读",\n'
        '  "key_findings": ["发现1", "发现2", "发现3"],\n'
        '  "sentiment_insight": "对情绪与争议点的说明",\n'
        '  "content_insight": "对内容领域、讨论主题或关注点的说明",\n'
        '  "recommendations": ["建议1", "建议2"],\n'
        '  "cautions": ["局限或风险提示"],\n'
        '  "quotes": [{"cid": "样本中的cid", "reason": "为什么选它作代表，不超过20字"}]\n'
        "}\n"
        "quotes 选 2-4 条，必须来自上面给的评论样本；不要生成 quote 的 text 字段。"
    )
    return system, user


def _extract_json(content: str) -> dict[str, Any]:
    text = (content or "").strip()
    text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\s*```$", "", text)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("{"), text.rfind("}")
        if start >= 0 and end > start:
            return json.loads(text[start : end + 1])
        raise


def _normalise_payload(payload: dict[str, Any], samples: list[dict[str, Any]]) -> dict[str, Any]:
    sample_by_cid = {c["cid"]: c for c in samples}
    quotes = []
    for item in payload.get("quotes") or []:
        if isinstance(item, str):
            item = {"cid": item, "reason": ""}
        if not isinstance(item, dict):
            continue
        cid = str(item.get("cid") or "")
        source = sample_by_cid.get(cid)
        if not source:
            continue
        quotes.append(
            {
                "cid": cid,
                "text": source["text_raw"],
                "video_id": source["video_id"],
                "video_title": source["video_title"],
                "reason": item.get("reason") or "",
            }
        )
    return {
        "headline": str(payload.get("headline") or "AI 洞察"),
        "summary": str(payload.get("summary") or ""),
        "key_findings": [str(x) for x in (payload.get("key_findings") or [])],
        "sentiment_insight": str(payload.get("sentiment_insight") or ""),
        "content_insight": str(payload.get("content_insight") or payload.get("topic_insight") or ""),
        "recommendations": [str(x) for x in (payload.get("recommendations") or [])],
        "cautions": [str(x) for x in (payload.get("cautions") or [])],
        "quotes": quotes,
    }


def call_llm(system: str, user: str) -> str:
    cfg = ai_config()
    if not (cfg["base"] and cfg["key"] and cfg["model"]):
        raise AIUnavailable("未配置 AI_API_BASE / AI_API_KEY / AI_MODEL")
    base = cfg["base"].rstrip("/")
    url = base if base.endswith("/chat/completions") else base + "/chat/completions"
    try:
        response = requests.post(
            url,
            headers={
                "Authorization": f"Bearer {cfg['key']}",
                "Content-Type": "application/json",
            },
            json={
                "model": cfg["model"],
                "temperature": 0.2,
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
            },
            timeout=90,
        )
        response.raise_for_status()
        content = response.json()["choices"][0]["message"]["content"]
        return content
    except Exception as exc:  # noqa: BLE001 - convert provider errors to a clean message
        raise AIUnavailable(f"AI 接口调用失败：{type(exc).__name__}: {exc}") from exc


def generate_insight(
    connection: sqlite3.Connection,
    scope: str,
    *,
    model_name: str | None = None,
) -> dict[str, Any]:
    """调用在线模型生成并写入 ai_insights；失败时抛出 AIUnavailable。"""
    if not ai_is_configured():
        raise AIUnavailable("未配置在线模型，当前展示预生成的 AI 洞察缓存")
    stats, samples, _ = _scope_stats(connection, scope)
    system, user = _prompt(stats, samples, scope_label(connection, scope))
    content = call_llm(system, user)
    payload = _normalise_payload(_extract_json(content), samples)
    payload["stats"] = stats
    cfg = ai_config()
    generated_at = now_iso()
    model = model_name or cfg["model"]
    connection.execute(
        """
        INSERT INTO ai_insights (scope, scope_label, model, generated_at, payload_json, source)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(scope) DO UPDATE SET
            scope_label=excluded.scope_label, model=excluded.model,
            generated_at=excluded.generated_at, payload_json=excluded.payload_json,
            source=excluded.source
        """,
        (
            scope,
            scope_label(connection, scope),
            model,
            generated_at,
            json.dumps(payload, ensure_ascii=False),
            "llm_api",
        ),
    )
    connection.commit()
    return {
        "scope": scope,
        "scope_label": scope_label(connection, scope),
        "model": model,
        "generated_at": generated_at,
        "source": "llm_api",
        "payload": payload,
    }


def ensure_cached_insight(connection: sqlite3.Connection, scope: str) -> dict[str, Any]:
    """用于 API：无精确缓存时退到可用的近邻 scope。"""
    resolved = resolve_scope(connection, category=scope.split(":", 1)[1] if scope.startswith("category:") else None,
                             video_id=scope.split(":", 1)[1] if scope.startswith("video:") else None)
    result = load_insight(connection, resolved)
    if result is None:
        raise AIUnavailable("还没有 AI 洞察缓存，请先生成")
    return result
