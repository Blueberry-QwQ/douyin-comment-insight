"""AI insights for arbitrary custom collection tasks.

Task scopes are not pre-generated, so each filtered task scope has:
1. an online OpenAI-compatible attempt when configured;
2. a deterministic local rule summary as the fallback.
"""

from __future__ import annotations

import json
import sqlite3
from collections import Counter
from typing import Any

from .ai import (
    AIUnavailable,
    _extract_json,
    _normalise_payload,
    _prompt,
    ai_config,
    ai_is_configured,
    call_llm,
    load_insight,
    now_iso,
)
from .topics import tfidf_keywords


def describe_filters(min_likes: int | None, top_per_video: int | None) -> str:
    parts: list[str] = []
    if top_per_video:
        parts.append(f"每视频点赞 Top {top_per_video}")
    if min_likes is not None:
        parts.append(f"最低 {min_likes} 赞")
    return "、".join(parts) if parts else "全部评论"


def task_ai_scope(min_likes: int | None, top_per_video: int | None) -> str:
    parts: list[str] = []
    if top_per_video:
        parts.append(f"top{int(top_per_video)}")
    if min_likes is not None:
        parts.append(f"min{int(min_likes)}")
    return "task" + (":" + "-".join(parts) if parts else "")


def _all_task_comments(connection: sqlite3.Connection) -> list[dict[str, Any]]:
    columns = {row["name"] for row in connection.execute("PRAGMA table_info(comments)")}
    reply_select = "c.is_reply" if "is_reply" in columns else "0 AS is_reply"
    rows = connection.execute(
        f"""
        SELECT c.cid, c.video_id, v.title AS video_title, v.category, c.text_raw,
               c.text_clean, c.is_meaningful, c.sentiment, c.sentiment_score,
               c.like_count, c.reply_count, c.created_at, c.ip_label, c.hour,
               {reply_select}
        FROM comments c JOIN videos v ON c.video_id = v.video_id
        ORDER BY c.created_at DESC, c.like_count DESC, c.cid
        """
    ).fetchall()
    return [dict(row) for row in rows]


def filtered_task_comments(
    connection: sqlite3.Connection,
    min_likes: int | None = None,
    top_per_video: int | None = None,
) -> list[dict[str, Any]]:
    comments = _all_task_comments(connection)
    if top_per_video:
        grouped: dict[str, list[dict[str, Any]]] = {}
        for comment in comments:
            grouped.setdefault(comment["video_id"], []).append(comment)
        kept: list[dict[str, Any]] = []
        for items in grouped.values():
            items.sort(
                key=lambda c: (
                    int(c.get("like_count") or 0),
                    str(c.get("created_at") or ""),
                    str(c.get("cid") or ""),
                ),
                reverse=True,
            )
            kept.extend(items[: int(top_per_video)])
        comments = kept
    if min_likes is not None:
        comments = [c for c in comments if int(c.get("like_count") or 0) >= int(min_likes)]
    return comments


def _task_stats(
    comments: list[dict[str, Any]],
    *,
    min_likes: int | None,
    top_per_video: int | None,
) -> dict[str, Any]:
    n = len(comments)
    sentiment = {
        key: sum(1 for c in comments if c.get("sentiment") == key)
        for key in ("positive", "neutral", "negative")
    }
    meaningful = [c for c in comments if int(c.get("is_meaningful") or 0)]
    keywords = [
        {"word": w, "weight": round(float(s), 4)}
        for w, s in tfidf_keywords([c.get("text_clean") or "" for c in meaningful], top_k=18)
    ]
    return {
        "sample_videos": len({c["video_id"] for c in comments}),
        "sample_comments": n,
        "top_level_comments": sum(1 for c in comments if not int(c.get("is_reply") or 0)),
        "reply_comments": sum(1 for c in comments if int(c.get("is_reply") or 0)),
        "meaningful_texts": len(meaningful),
        "sentiment_counts": sentiment,
        "positive_rate": round(sentiment["positive"] / n * 100, 1) if n else 0.0,
        "neutral_rate": round(sentiment["neutral"] / n * 100, 1) if n else 0.0,
        "negative_rate": round(sentiment["negative"] / n * 100, 1) if n else 0.0,
        "top_categories": [
            {"category": category, "count": count}
            for category, count in Counter(c.get("category") for c in comments).most_common(8)
        ],
        "hourly_counts": [
            {"hour": hour, "count": count}
            for hour, count in sorted(Counter(c["hour"] for c in comments if c.get("hour") is not None).items())
        ],
        "keyword_candidates": keywords,
        "filter": describe_filters(min_likes, top_per_video),
        "filters": {"min_likes": min_likes, "top_per_video": top_per_video},
        "data_caveat": "这是匿名公开页面可见的有限评论样本，不代表平台全量评论，也不代表全部高赞评论。",
    }


def _sample_comments(comments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    chosen: list[dict[str, Any]] = []
    seen: set[str] = set()
    for comment in sorted(
        comments,
        key=lambda c: (
            -int(c.get("like_count") or 0),
            str(c.get("created_at") or ""),
            str(c.get("cid") or ""),
        ),
    )[:12]:
        if comment["cid"] not in seen:
            chosen.append(comment)
            seen.add(comment["cid"])
    for key in ("negative", "neutral"):
        for comment in [c for c in comments if c.get("sentiment") == key][:6]:
            if comment["cid"] not in seen:
                chosen.append(comment)
                seen.add(comment["cid"])
    for comment in sorted(comments, key=lambda c: str(c.get("created_at") or ""), reverse=True)[:12]:
        if comment["cid"] not in seen:
            chosen.append(comment)
            seen.add(comment["cid"])
    return chosen[:36]


def _rule_payload(
    stats: dict[str, Any],
    samples: list[dict[str, Any]],
    label: str,
) -> dict[str, Any]:
    n = int(stats["sample_comments"])
    pos = float(stats["positive_rate"])
    neu = float(stats["neutral_rate"])
    neg = float(stats["negative_rate"])
    keyword_list = [item["word"] for item in stats.get("keyword_candidates") or []]
    keywords_text = "、".join(keyword_list[:6]) if keyword_list else "暂无明显关键词"
    top_liked = sorted(samples, key=lambda c: -int(c.get("like_count") or 0))[:2]
    negative = [c for c in samples if c.get("sentiment") == "negative"][:1]
    neutral = [c for c in samples if c.get("sentiment") == "neutral"][:1]
    if not n:
        headline = "当前筛选范围暂无评论"
        summary = "当前任务或筛选条件下没有可用评论，暂时无法形成情绪与内容判断。"
    elif pos >= 60:
        headline = "正向声量占主导，认可与支持更突出"
        summary = (
            f"本次样本共 {n} 条评论，正向率 {pos}%、中性率 {neu}%、负向率 {neg}%。"
            f"讨论关键词集中在 {keywords_text}，整体以认可、夸赞或积极反馈为主。"
        )
    elif neu >= 50:
        headline = "中性讨论为主，观望与提问更常见"
        summary = (
            f"本次样本共 {n} 条评论，中性率 {neu}%、正向率 {pos}%、负向率 {neg}%。"
            f"讨论关键词包括 {keywords_text}，用户更多是在补充信息、提问或观察。"
        )
    elif neg >= 30:
        headline = "负向讨论较集中，需要关注争议点"
        summary = (
            f"本次样本共 {n} 条评论，负向率 {neg}%、正向率 {pos}%、中性率 {neu}%。"
            f"讨论关键词包括 {keywords_text}，需要回看原文区分内容批评、风险担忧和情绪表达。"
        )
    else:
        headline = "情绪分布较均衡，正负观点并存"
        summary = (
            f"本次样本共 {n} 条评论，正向率 {pos}%、中性率 {neu}%、负向率 {neg}%。"
            f"讨论关键词包括 {keywords_text}，评论呈现出多元观点和一定分化。"
        )
    findings: list[str] = []
    if n:
        findings.append(f"样本含 {stats['sample_videos']} 个视频、{n} 条评论，其中有效文本 {stats['meaningful_texts']} 条。")
        findings.append(f"情绪结构为正向 {pos}%、中性 {neu}%、负向 {neg}%。")
        if top_liked:
            first = top_liked[0]
            findings.append(
                f"点赞最高的样本评论获 {int(first.get('like_count') or 0)} 赞，属于"
                f"“{_sentiment_name(first.get('sentiment'))}”评价。"
            )
        if keyword_list:
            findings.append(f"TF-IDF 关键词主要包括：{keywords_text}。")
    quotes: list[dict[str, str]] = []
    for comment in top_liked:
        quotes.append({"cid": comment["cid"], "reason": "点赞较高的代表评论"})
    for comment in negative + neutral:
        if comment["cid"] not in {q["cid"] for q in quotes}:
            quotes.append({"cid": comment["cid"], "reason": "补充另一种情绪视角"})
    payload = {
        "headline": headline,
        "summary": summary,
        "key_findings": findings[:4],
        "sentiment_insight": (
            f"正向 {stats['sentiment_counts']['positive']} 条、中性 {stats['sentiment_counts']['neutral']} 条、"
            f"负向 {stats['sentiment_counts']['negative']} 条；高赞评论反映的是其中一部分样本。"
            if n
            else "暂无评论样本。"
        ),
        "content_insight": (
            f"当前范围的关键词为 {keywords_text}；这些词只代表可见样本中的显著词，不代表完整话题结构。"
            if n
            else "暂无内容线索。"
        ),
        "recommendations": [
            "先回看高赞评论原文，再决定是否以这些观点作为运营判断依据。",
            "如需比较领域或视频差异，请保持相同的匿名查看状态和筛选口径。",
        ],
        "cautions": [
            "匿名视图每个视频最多可见约 10 条一级评论，这是样本边界而非全部评论。",
            "高赞筛选只针对已采集评论；结果不代表全部高赞评论或平台整体民意。",
        ],
        "quotes": quotes[:4],
    }
    return _normalise_payload(payload, samples)


def _sentiment_name(key: str | None) -> str:
    return {"positive": "正向", "neutral": "中性", "negative": "负向"}.get(str(key), "未知")


def generate_task_insight(
    connection: sqlite3.Connection,
    *,
    label: str,
    min_likes: int | None = None,
    top_per_video: int | None = None,
    allow_online: bool = True,
    force_online: bool = False,
) -> dict[str, Any]:
    scope = task_ai_scope(min_likes, top_per_video)
    existing = load_insight(connection, scope)
    if existing and not force_online:
        return existing

    comments = filtered_task_comments(connection, min_likes, top_per_video)
    stats = _task_stats(comments, min_likes=min_likes, top_per_video=top_per_video)
    samples = _sample_comments(comments)
    filters_text = describe_filters(min_likes, top_per_video)
    full_label = f"{label} · {filters_text}" if filters_text != "全部评论" else label
    payload: dict[str, Any] | None = None
    source = "rule_fallback"
    model = "local-rule-v1"
    notice = "尚未配置在线 AI（可在本地任务页填写自己的 API）；当前使用本地规则摘要。"

    # For explicit regenerate attempts or the initial configured online run,
    # try the online model first. Any failure falls back deterministically.
    should_try_online = bool(force_online or (allow_online and not existing))
    if should_try_online and ai_is_configured():
        try:
            system, user = _prompt(stats, samples, full_label)
            content = call_llm(system, user)
            payload = _normalise_payload(_extract_json(content), samples)
            source = "llm_api"
            model = ai_config().get("model") or "unknown"
            notice = ""
        except (AIUnavailable, ValueError, KeyError, json.JSONDecodeError) as exc:
            notice = f"在线模型不可用（{type(exc).__name__}），已使用本地规则摘要。"
        except Exception as exc:  # noqa: BLE001 - a provider error must not break the dashboard
            notice = f"在线模型调用失败（{type(exc).__name__}），已使用本地规则摘要。"
    elif should_try_online and not ai_is_configured():
        notice = "尚未配置在线 AI（可在本地任务页填写自己的 API），已使用本地规则摘要。"

    if payload is None:
        payload = _rule_payload(stats, samples, label)
    payload["stats"] = stats
    if notice:
        payload["notice"] = notice
    generated_at = now_iso()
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
            full_label,
            model,
            generated_at,
            json.dumps(payload, ensure_ascii=False),
            source,
        ),
    )
    connection.execute(
        "UPDATE meta SET value = ? WHERE key = 'ai_insights'",
        ("1",),
    )
    connection.commit()
    return {
        "scope": scope,
        "scope_label": full_label,
        "model": model,
        "generated_at": generated_at,
        "source": source,
        "payload": payload,
    }
