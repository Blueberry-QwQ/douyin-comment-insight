#!/usr/bin/env python
"""代码优化基准：批量入库 vs 逐条提交；看板 API 冷/热缓存。"""

from __future__ import annotations

import json
import sqlite3
import statistics
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import create_app  # noqa: E402
from douyin_insight.config import DB_PATH  # noqa: E402
from douyin_insight.database import connect  # noqa: E402

TEMP_DIR = ROOT / ".tmp_bench"
TEMP_DIR.mkdir(exist_ok=True)


def comment_rows() -> list[tuple[str, str, str]]:
    connection = connect(DB_PATH)
    rows = connection.execute("SELECT cid, video_id, text_raw FROM comments").fetchall()
    connection.close()
    return [(row["cid"], row["video_id"], row["text_raw"]) for row in rows]


def create_bench_table(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(path)
    connection.execute("PRAGMA synchronous = FULL")
    connection.execute(
        "CREATE TABLE bench_comments (cid TEXT PRIMARY KEY, video_id TEXT, text_raw TEXT)"
    )
    connection.commit()
    return connection


def bench_row_by_row(rows: list[tuple[str, str, str]]) -> float:
    path = TEMP_DIR / "row_by_row.db"
    if path.exists():
        path.unlink()
    connection = create_bench_table(path)
    started = time.perf_counter()
    for row in rows:
        connection.execute("INSERT INTO bench_comments VALUES (?, ?, ?)", row)
        connection.commit()
    elapsed = time.perf_counter() - started
    connection.close()
    path.unlink(missing_ok=True)
    return elapsed


def bench_bulk(rows: list[tuple[str, str, str]]) -> float:
    path = TEMP_DIR / "bulk.db"
    if path.exists():
        path.unlink()
    connection = create_bench_table(path)
    started = time.perf_counter()
    connection.executemany("INSERT INTO bench_comments VALUES (?, ?, ?)", rows)
    connection.commit()
    elapsed = time.perf_counter() - started
    connection.close()
    path.unlink(missing_ok=True)
    return elapsed


def bench_api() -> dict:
    app = create_app(DB_PATH)
    client = app.test_client()
    client.get("/api/health")
    connection = connect(DB_PATH)
    categories = [row["category"] for row in connection.execute("SELECT DISTINCT category FROM videos ORDER BY category").fetchall()]
    connection.close()
    cold, warm, headers = [], [], []
    for category in categories:
        url = f"/api/dashboard?category={category}"
        started = time.perf_counter()
        first = client.get(url)
        cold.append(time.perf_counter() - started)
        headers.append(first.headers.get("X-Cache"))
        started = time.perf_counter()
        second = client.get(url)
        warm.append(time.perf_counter() - started)
        headers.append(second.headers.get("X-Cache"))
    return {
        "categories": categories,
        "cold_ms_median": round(statistics.median(cold) * 1000, 2),
        "warm_ms_median": round(statistics.median(warm) * 1000, 2),
        "cache_headers": headers,
    }


def main() -> int:
    rows = comment_rows()
    baseline = [bench_row_by_row(rows) for _ in range(3)]
    optimized = [bench_bulk(rows) for _ in range(3)]
    api = bench_api()
    result = {
        "rows": len(rows),
        "bulk_insert": {
            "row_by_row_commit_ms_median": round(statistics.median(baseline) * 1000, 2),
            "executemany_ms_median": round(statistics.median(optimized) * 1000, 2),
            "speedup": round(statistics.median(baseline) / statistics.median(optimized), 2),
            "runs_row_by_row_ms": [round(x * 1000, 2) for x in baseline],
            "runs_executemany_ms": [round(x * 1000, 2) for x in optimized],
        },
        "dashboard_api_cache": api,
    }
    out = ROOT / "docs" / "benchmark_results.json"
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
