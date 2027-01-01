#!/usr/bin/env python
"""构建 GitHub Pages 用的纯静态展示版（输出到 docs/）。

静态版包含：
- 全局、每个内容领域、每个视频的预计算 dashboard 数据；
- 全部评论的客户端筛选、排序、分页数据；
- 全部 AI 洞察缓存和封面图；
- 与其他页面共享的 Vue/ECharts 前端代码。

动态采集、SQLite 和在线 AI 接口仍在本地 Flask 版本中运行，静态页是展示用快照。
"""

from __future__ import annotations

import json
import argparse
import shutil
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import dashboard_payload  # noqa: E402
from douyin_insight.ai import load_insight  # noqa: E402
from douyin_insight.config import DB_PATH, STATIC_DIR  # noqa: E402
from douyin_insight.database import connect  # noqa: E402

OUT_DIR = ROOT / "docs"
SHANGHAI = ZoneInfo("Asia/Shanghai")


def slim_payload(payload: dict) -> dict:
    data = dict(payload)
    data.pop("videos", None)
    data.pop("meta", None)
    return data


def load_all_comments(connection: sqlite3.Connection) -> list[dict]:
    rows = connection.execute(
        """
        SELECT c.cid, c.video_id, v.title AS video_title, v.author, v.category,
               c.text_raw, c.text_clean, c.is_meaningful, c.like_count, c.reply_count,
               c.ip_label, c.created_at, c.date, c.sentiment, c.sentiment_score,
               c.hour, c.weekday
        FROM comments c JOIN videos v ON v.video_id = c.video_id
        ORDER BY c.created_at DESC, c.like_count DESC, c.cid
        """
    ).fetchall()
    return [dict(row) for row in rows]


def build(base_href: str | None = None) -> dict:
    if not DB_PATH.exists():
        raise SystemExit("数据库不存在，请先运行 scripts/build_database.py")
    connection = connect(DB_PATH)
    all_payload = dashboard_payload(connection, {})
    videos = []
    for video in all_payload["videos"]:
        item = dict(video)
        if item.get("cover", "").startswith("/static/"):
            item["cover"] = item["cover"].removeprefix("/")
        videos.append(item)
    meta = all_payload["meta"]
    dashboards = {"all": slim_payload(all_payload)}
    for category in all_payload.get("category_options") or []:
        dashboards[f"category:{category}"] = slim_payload(
            dashboard_payload(connection, {"category": category})
        )
    for video in all_payload["videos"]:
        dashboards[f"video:{video['video_id']}"] = slim_payload(
            dashboard_payload(connection, {"video_id": video["video_id"]})
        )
    insights = {}
    for row in connection.execute("SELECT scope FROM ai_insights ORDER BY scope").fetchall():
        insight = load_insight(connection, row["scope"])
        if insight:
            insights[row["scope"]] = insight
    comments = load_all_comments(connection)
    connection.close()

    bundle = {
        "generated_at": datetime.now(SHANGHAI).isoformat(timespec="seconds"),
        "videos": videos,
        "meta": meta,
        "dashboards": dashboards,
        "insights": insights,
        "comments": comments,
        "bundle_note": "GitHub Pages 静态展示快照；完整采集、数据库与在线模型接口见本地 Flask 版本。",
    }
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    # 复制前端静态资源。只复制运行网站需要的文件，避免旧截图进入 Pages。
    for folder in ("css", "js", "vendor", "covers"):
        source = STATIC_DIR / folder
        if source.exists():
            shutil.copytree(source, OUT_DIR / "static" / folder, dirs_exist_ok=True)
    shutil.copy2(STATIC_DIR / "favicon.svg", OUT_DIR / "static" / "favicon.svg")
    (OUT_DIR / "data").mkdir(parents=True, exist_ok=True)
    bundle_text = json.dumps(bundle, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    (OUT_DIR / "data" / "static_bundle.js").write_text(
        "window.__DOUYIN_STATIC_BUNDLE__ = " + bundle_text + ";\n",
        encoding="utf-8",
        newline="\n",
    )
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    html = html.replace('href="/static/', 'href="static/').replace('src="/static/', 'src="static/')
    if base_href:
        html = html.replace("<head>", f'<head>\n  <base href="{base_href.rstrip("/")}/">', 1)
    script_line = '<script src="static/js/app.js"></script>'
    replacement = (
        '<script src="data/static_bundle.js"></script>\n'
        '<script src="static/js/static-adapter.js"></script>\n'
        '<script src="static/js/app.js"></script>'
    )
    if script_line not in html:
        raise SystemExit("cannot find app.js script line in static/index.html")
    html = html.replace(script_line, replacement)
    (OUT_DIR / "index.html").write_text(html, encoding="utf-8", newline="\n")
    (OUT_DIR / ".nojekyll").write_text("", encoding="utf-8", newline="\n")
    (OUT_DIR / "site_build_info.json").write_text(
        json.dumps(
            {
                "generated_at": bundle["generated_at"],
                "videos": len(videos),
                "comments": len(comments),
                "dashboards": len(dashboards),
                "insights": len(insights),
                "static_bundle_bytes": (OUT_DIR / "data" / "static_bundle.js").stat().st_size,
                "source": "data/douyin_insight.db",
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
        newline="\n",
    )
    return {
        "out_dir": str(OUT_DIR),
        "videos": len(videos),
        "comments": len(comments),
        "dashboards": len(dashboards),
        "insights": len(insights),
        "bundle_bytes": (OUT_DIR / "data" / "static_bundle.js").stat().st_size,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--base-href",
        help="可选的 <base href>，例如部署时指向 GitHub 仓库的 jsDelivr 资产目录",
    )
    args = parser.parse_args()
    print(json.dumps(build(args.base_href), ensure_ascii=False, indent=2))
