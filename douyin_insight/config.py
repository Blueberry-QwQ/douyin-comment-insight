"""项目路径与运行配置。"""

from __future__ import annotations

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RAW_VIDEO_DIR = ROOT / "data" / "raw" / "videos"
RAW_RELATED_DIR = ROOT / "data" / "raw" / "related"
SEED_FILE = ROOT / "data" / "seeds.txt"
SELECTION_FILE = ROOT / "data" / "selected_videos.json"
DB_PATH = ROOT / "data" / "douyin_insight.db"
STATIC_DIR = ROOT / "static"
COVER_DIR = STATIC_DIR / "covers"
AI_CACHE_FILE = ROOT / "data" / "ai_insights_seed.json"
TASK_DIR = ROOT / "data" / "tasks"

# 匿名任务采集的默认与硬限制；任务数据全部保存在本机 data/tasks/ 下。
MAX_TASK_VIDEOS = 20
MAX_CANDIDATES = 60
ANONYMOUS_COMMENT_LIMIT = 10


def load_dotenv(path: Path | None = None) -> None:
    """读取项目根目录下的 .env；不依赖第三方 dotenv 包。"""
    env_path = path or (ROOT / ".env")
    if not env_path.exists():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


load_dotenv()

# Optional local Douyin login. The profile directory must stay outside the
# project and is never committed, packaged, or copied into task databases.
LOGIN_PROFILE_DIR = Path(
    os.environ.get("DOUYIN_PROFILE_DIR", "").strip()
    or (ROOT.parent / "douyin-login-profile")
).expanduser()
LOGIN_ENTRY_URL = (
    os.environ.get("DOUYIN_LOGIN_ENTRY_URL", "").strip()
    or "https://www.douyin.com/video/7561330012658928954"
)
try:
    LOGIN_WAIT_SECONDS = int(os.environ.get("DOUYIN_LOGIN_WAIT_SECONDS", "300"))
except (TypeError, ValueError):
    LOGIN_WAIT_SECONDS = 300
LOGIN_WAIT_SECONDS = min(1800, max(30, LOGIN_WAIT_SECONDS))

# Comment caps. Anonymous collection remains fixed at the public view limit.
LOGGED_IN_COMMENT_LIMIT_DEFAULT = 30
LOGGED_IN_COMMENT_LIMIT_MAX = 100
AUTHENTICATED_TASK_DELAY_SECONDS = 3.0
