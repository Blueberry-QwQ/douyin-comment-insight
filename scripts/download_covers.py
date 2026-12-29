#!/usr/bin/env python
"""下载入选视频的公开封面图到 static/covers，供看板视频矩阵使用。"""

from __future__ import annotations

import argparse
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from douyin_insight.config import COVER_DIR, RAW_VIDEO_DIR, SELECTION_FILE  # noqa: E402


def selected_ids(path: Path) -> list[str]:
    if not path.exists():
        return [p.stem for p in RAW_VIDEO_DIR.glob("*.json")]
    raw = json.loads(path.read_text(encoding="utf-8"))
    videos = raw.get("videos", raw) if isinstance(raw, dict) else raw
    return [str(item["video_id"] if isinstance(item, dict) else item) for item in videos]


def download_one(video_id: str, force: bool = False) -> tuple[str, str]:
    existing = list(COVER_DIR.glob(f"{video_id}.*"))
    if existing and not force:
        return video_id, f"exists:{existing[0].name}"
    raw_path = RAW_VIDEO_DIR / f"{video_id}.json"
    if not raw_path.exists():
        return video_id, "no_raw_record"
    record = json.loads(raw_path.read_text(encoding="utf-8"))
    url = record.get("cover_url")
    if not url:
        return video_id, "no_cover_url"
    try:
        response = requests.get(
            url,
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/143 Safari/537.36",
                "Referer": "https://www.douyin.com/",
            },
            timeout=25,
        )
        response.raise_for_status()
        content_type = (response.headers.get("content-type") or "").lower()
        if not content_type.startswith("image/"):
            return video_id, f"not_image:{content_type[:30]}"
        suffix = {"image/jpeg": ".jpg", "image/webp": ".webp", "image/png": ".png"}.get(
            content_type.split(";")[0].strip(), ".jpg"
        )
        COVER_DIR.mkdir(parents=True, exist_ok=True)
        (COVER_DIR / f"{video_id}{suffix}").write_bytes(response.content)
        return video_id, f"ok:{suffix}:{len(response.content)}"
    except Exception as exc:  # noqa: BLE001
        return video_id, f"error:{type(exc).__name__}:{exc}"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--selection", type=Path, default=SELECTION_FILE)
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()
    ids = selected_ids(args.selection)
    print(f"downloading covers for {len(ids)} videos", flush=True)
    with ThreadPoolExecutor(max_workers=4) as pool:
        for video_id, result in pool.map(lambda v: download_one(v, args.force), ids):
            print(f"{video_id}: {result}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

