#!/usr/bin/env python
"""把 data/ai_insights_seed.json 写入已有数据库（不重建清洗结果）。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from douyin_insight.config import AI_CACHE_FILE, DB_PATH  # noqa: E402
from douyin_insight.database import connect  # noqa: E402


def main() -> int:
    entries = json.loads(AI_CACHE_FILE.read_text(encoding="utf-8"))
    if not isinstance(entries, list):
        raise SystemExit("ai_insights_seed.json must contain a list")
    connection = connect(DB_PATH)
    connection.executemany(
        """
        INSERT OR REPLACE INTO ai_insights
            (scope, scope_label, model, generated_at, payload_json, source)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        [
            (
                entry["scope"],
                entry.get("scope_label") or "",
                entry.get("model") or "",
                entry.get("generated_at") or "",
                json.dumps(entry.get("payload") or {}, ensure_ascii=False),
                entry.get("source") or "dsh_cached",
            )
            for entry in entries
        ],
    )
    connection.commit()
    count = connection.execute("SELECT COUNT(*) AS n FROM ai_insights").fetchone()["n"]
    connection.close()
    print(f"seeded {len(entries)} insights into {DB_PATH}; total={count}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
