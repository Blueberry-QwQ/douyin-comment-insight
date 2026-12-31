#!/usr/bin/env python
"""录屏/答辩时快速展示采集证据与数据库统计，不修改任何数据。"""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from douyin_insight.config import DB_PATH  # noqa: E402


def main() -> int:
    connection = sqlite3.connect(DB_PATH)
    connection.row_factory = sqlite3.Row
    print("=" * 64)
    print("DOU PULSE · 课程设计数据证据")
    print("=" * 64)
    for table in ("videos", "raw_comments", "comments", "ai_insights", "meta"):
        count = connection.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"]
        print(f"{table:14s} {count:>6d} rows")
    print("-" * 64)
    row = connection.execute(
        "SELECT video_id, title, page_meta_json FROM videos WHERE video_id = '7561330012658928954'"
    ).fetchone()
    if row:
        print("示例视频：", row["title"][:72])
        print("page_meta：")
        print(json.dumps(json.loads(row["page_meta_json"]), ensure_ascii=False, indent=2))
    print("-" * 64)
    print("情感分布：")
    for row in connection.execute("SELECT sentiment, COUNT(*) AS n FROM comments GROUP BY sentiment ORDER BY n DESC"):
        print(f"  {row['sentiment']:9s} {row['n']:>4d}")
    print("内容领域：")
    for row in connection.execute(
        """
        SELECT category, COUNT(*) AS n FROM videos v JOIN comments c
        ON c.video_id = v.video_id GROUP BY category ORDER BY n DESC
        """
    ):
        print(f"  {row['category']:8s} {row['n']:>4d}")
    connection.close()
    print("=" * 64)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
