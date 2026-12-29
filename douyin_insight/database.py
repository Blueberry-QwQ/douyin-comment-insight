"""SQLite 表结构与连接工具。"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from .config import DB_PATH

SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE videos (
    video_id TEXT PRIMARY KEY,
    url TEXT NOT NULL,
    title TEXT,
    author TEXT,
    author_follower_count INTEGER DEFAULT 0,
    publish_time TEXT,
    duration_ms INTEGER DEFAULT 0,
    hashtags_json TEXT,
    category TEXT,
    cover_url TEXT,
    cover_file TEXT,
    like_count INTEGER DEFAULT 0,
    comment_count INTEGER DEFAULT 0,
    share_count INTEGER DEFAULT 0,
    collect_count INTEGER DEFAULT 0,
    collected_at TEXT,
    collected_count INTEGER DEFAULT 0,
    pages_observed INTEGER DEFAULT 0,
    page_meta_json TEXT
);

CREATE TABLE raw_comments (
    cid TEXT PRIMARY KEY,
    video_id TEXT NOT NULL,
    crawl_order INTEGER,
    text_raw TEXT,
    like_count INTEGER DEFAULT 0,
    reply_count INTEGER DEFAULT 0,
    ip_label TEXT,
    create_time INTEGER,
    created_at TEXT,
    user_hash TEXT,
    is_author_digged INTEGER DEFAULT 0,
    FOREIGN KEY (video_id) REFERENCES videos(video_id)
);

CREATE TABLE comments (
    cid TEXT PRIMARY KEY,
    video_id TEXT NOT NULL,
    text_raw TEXT,
    text_clean TEXT,
    char_count INTEGER,
    is_meaningful INTEGER,
    emoji_tokens_json TEXT,
    like_count INTEGER DEFAULT 0,
    reply_count INTEGER DEFAULT 0,
    ip_label TEXT,
    created_at TEXT,
    date TEXT,
    hour INTEGER,
    weekday INTEGER,
    user_hash TEXT,
    sentiment TEXT,
    sentiment_score REAL,
    snow_probability REAL,
    emoji_score REAL,
    sentiment_method TEXT,
    topic_id INTEGER DEFAULT 0,
    topic_label TEXT,
    topic_terms_json TEXT,
    FOREIGN KEY (video_id) REFERENCES videos(video_id),
    FOREIGN KEY (topic_id) REFERENCES topics(topic_id)
);

CREATE TABLE topics (
    topic_id INTEGER PRIMARY KEY,
    label TEXT NOT NULL,
    terms_json TEXT,
    comment_count INTEGER DEFAULT 0
);

CREATE TABLE ai_insights (
    scope TEXT PRIMARY KEY,
    scope_label TEXT,
    model TEXT,
    generated_at TEXT,
    payload_json TEXT,
    source TEXT
);

CREATE TABLE meta (
    key TEXT PRIMARY KEY,
    value TEXT
);

CREATE INDEX idx_comments_video ON comments(video_id);
CREATE INDEX idx_comments_sentiment ON comments(sentiment);
CREATE INDEX idx_comments_created ON comments(created_at);
CREATE INDEX idx_comments_topic ON comments(topic_id);
CREATE INDEX idx_comments_likes ON comments(like_count DESC);
CREATE INDEX idx_comments_region ON comments(ip_label);
CREATE INDEX idx_comments_meaningful ON comments(is_meaningful);
CREATE INDEX idx_raw_video ON raw_comments(video_id);
CREATE INDEX idx_videos_category ON videos(category);
"""


def connect(db_path: str | Path = DB_PATH) -> sqlite3.Connection:
    connection = sqlite3.connect(str(db_path))
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA journal_mode = WAL")
    connection.execute("PRAGMA synchronous = NORMAL")
    return connection


def create_schema(connection: sqlite3.Connection) -> None:
    connection.executescript(SCHEMA)

